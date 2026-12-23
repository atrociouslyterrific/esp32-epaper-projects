"""Train Pip's brain with reinforcement learning (PPO) and export it for the ESP32.

Runs on GitHub Actions. Outputs:
  PipAI/pip_brain.h          - the trained network as C arrays + forward pass
  training/out/trajectory.txt - a recorded run the C test replays to check C == Python
  training/out/report.md      - how different personalities behave
"""
import json
import os
import sys
import time

import numpy as np
import torch
import torch.nn as nn

# The brain and the voice train at the same time on GitHub's 4-core machine: 2 cores each.
torch.set_num_threads(int(os.environ.get("PIP_THREADS", "2")))

sys.path.insert(0, os.path.dirname(__file__))
import pip_world as W  # noqa: E402
import gentle  # noqa: E402
import status_file  # noqa: E402

SEED = 7
HIDDEN = 512  # neurons per hidden layer (was 256, 160, 96, 48)
ENVS = 128
ROLLOUT = 256
UPDATES = int(os.environ.get("PIP_UPDATES", "1500"))            # training from scratch
CONTINUE_UPDATES = int(os.environ.get("PIP_CONTINUE_UPDATES", "600"))  # nightly top-up from the last version
CONTINUE_LR = 3e-5   # top-ups: small steps (was 1.5e-4, which kept knocking a good brain off its best)
GROWN_LR = 1.5e-4    # a brain that just got new neurons or senses has more to learn
GAMMA, LAM = 0.99, 0.95
CLIP, ENT_COEF, VF_COEF, LR = 0.2, 0.005, 0.5, 3e-4
EPOCHS, MINIBATCH = 4, 4096

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "training", "out")
CKPT_IN = os.path.join(ROOT, "training", "ckpt", "brain.pt")  # downloaded by the workflow, if any
STATUS_PATH = os.path.join(OUT, "status.json")
STATUS = {"state": "starting", "update": 0, "total_updates": UPDATES, "elapsed_s": 0,
          "reward_history": [], "action_mix": [], "personalities": None,
          "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
          "run_url": os.environ.get("RUN_URL", ""), "commit": os.environ.get("GITHUB_SHA", "")[:7]}


@status_file.one_at_a_time(STATUS_PATH)
def write_status(**changes):
    """Save training progress; the workflow uploads this file for the status website."""
    STATUS.update(changes)
    STATUS["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    try:  # the voice and motion models train at the same time and write their own parts: keep them
        saved = json.load(open(STATUS_PATH))
        for part in ("voice", "motion"):
            if saved.get(part) is not None:
                STATUS[part] = saved[part]
    except Exception:
        pass
    status_file.save(STATUS_PATH, STATUS)


class Actor(nn.Module):
    def __init__(self):
        super().__init__()
        self.l1 = nn.Linear(W.N_FEATURES, HIDDEN)
        self.l2 = nn.Linear(HIDDEN, HIDDEN)
        self.l3 = nn.Linear(HIDDEN, W.N_ACTIONS)

    def forward(self, x):
        return self.l3(torch.tanh(self.l2(torch.tanh(self.l1(x)))))


def make_critic():
    return nn.Sequential(nn.Linear(W.N_FEATURES, 64), nn.Tanh(), nn.Linear(64, 64), nn.Tanh(), nn.Linear(64, 1))


def load_checkpoint():
    """The last saved brain, if the workflow downloaded one and it still fits."""
    if not os.path.exists(CKPT_IN):
        return None
    try:
        ck = torch.load(CKPT_IN, map_location="cpu")
        a, c = Actor(), make_critic()
        a.load_state_dict(ck["actor"])
        c.load_state_dict(ck["critic"])
        return ck
    except Exception as e:  # e.g. the network shape changed: grow the saved brain into the new shape
        try:
            return grow_checkpoint(ck)
        except Exception as e2:
            print("checkpoint not usable, training from scratch:", e, "/", e2, flush=True)
            return None


def grow_state(new_sd, old_sd):
    """Put a smaller saved network inside a bigger new one without changing what it does.
    Old neurons keep their weights and ignore the new senses/neurons (weight 0); new neurons
    start random, but their outputs are weighted 0 at first, so the brain acts exactly as before
    and the new neurons only join in as training finds a use for them."""
    out = {}
    for k, new in new_sd.items():
        old = old_sd[k]
        t = new.clone()
        if new.dim() == 2:
            o, i = min(old.shape[0], new.shape[0]), min(old.shape[1], new.shape[1])
            t[:o, :] = 0
            t[:o, :i] = old[:o, :i]
        else:
            o = min(old.shape[0], new.shape[0])
            t[:o] = old[:o]
        out[k] = t
    return out


def grow_checkpoint(ck):
    a, c = Actor(), make_critic()
    a.load_state_dict(grow_state(a.state_dict(), ck["actor"]))
    c.load_state_dict(grow_state(c.state_dict(), ck["critic"]))
    old_in = ck["actor"]["l1.weight"].shape
    print(f"growing the saved brain v{ck['gen']} ({old_in[0]} neurons, {old_in[1]} senses) into "
          f"{HIDDEN} neurons, {W.N_FEATURES} senses - it keeps everything it learned", flush=True)
    return {"actor": a.state_dict(), "critic": c.state_dict(), "gen": ck["gen"], "score": ck.get("score"), "grown": True}


def train(ck=None):
    # A new seed every run. (It used to depend only on the version number, so when the old version
    # was kept, the next run repeated the same practice.) The big offset stays clear of the test seeds.
    run = int(os.environ.get("GITHUB_RUN_NUMBER", "0")) * 100 + int(os.environ.get("GITHUB_RUN_ATTEMPT", "0"))
    seed = SEED + 1_000_000 + run + (ck["gen"] if ck else 0)
    print(f"practice seed {seed}", flush=True)
    torch.manual_seed(seed)
    rng = np.random.default_rng(seed)
    world = W.World(ENVS, rng)
    actor, critic = Actor(), make_critic()
    opt = torch.optim.Adam(list(actor.parameters()) + list(critic.parameters()), lr=LR)
    updates = UPDATES
    if ck:
        actor.load_state_dict(ck["actor"])
        critic.load_state_dict(ck["critic"])
        # The optimizer starts empty: a saved one may come from a practice run that was rejected.
        peak = GROWN_LR if ck.get("grown") else CONTINUE_LR
        updates = UPDATES if ck.get("grown") else CONTINUE_UPDATES  # a grown brain has new senses to learn
        print(f"biggest step size {peak:g}", flush=True)
        print(f"continuing from brain version {ck['gen']} for {updates} updates", flush=True)
    STATUS["total_updates"] = updates

    start = time.time()
    for update in range(updates):
        if ck:
            for g in opt.param_groups:
                g["lr"] = gentle.step_size(update, updates, peak)
        obs = np.zeros((ROLLOUT, ENVS, W.N_FEATURES), dtype=np.float32)
        acts = np.zeros((ROLLOUT, ENVS), dtype=np.int64)
        logps = np.zeros((ROLLOUT, ENVS), dtype=np.float32)
        rews = np.zeros((ROLLOUT, ENVS), dtype=np.float32)
        dones = np.zeros((ROLLOUT, ENVS), dtype=np.float32)
        vals = np.zeros((ROLLOUT + 1, ENVS), dtype=np.float32)

        for t in range(ROLLOUT):
            se = world.senses()
            W.observe(world.st, se)
            x = W.features(world.st, se, world.traits).astype(np.float32)
            with torch.no_grad():
                xt = torch.from_numpy(x)
                dist = torch.distributions.Categorical(logits=actor(xt))
                a = dist.sample()
                logps[t] = dist.log_prob(a).numpy()
                vals[t] = critic(xt).squeeze(-1).numpy()
            a = a.numpy()
            W.act(world.st, se, world.traits, a)
            rews[t] = W.reward(world.st, world.traits, a)
            obs[t], acts[t] = x, a
            dones[t] = world.advance(a)

        # Bootstrap value of the next state (without consuming senses permanently is not
        # possible, so we approximate it with the last value; fine for long episodes).
        vals[ROLLOUT] = vals[ROLLOUT - 1]

        adv = np.zeros_like(rews)
        last = np.zeros(ENVS, dtype=np.float32)
        for t in reversed(range(ROLLOUT)):
            nonterm = 1.0 - dones[t]
            delta = rews[t] + GAMMA * vals[t + 1] * nonterm - vals[t]
            last = delta + GAMMA * LAM * nonterm * last
            adv[t] = last
        ret = adv + vals[:ROLLOUT]

        b_obs = torch.from_numpy(obs.reshape(-1, W.N_FEATURES))
        b_act = torch.from_numpy(acts.reshape(-1))
        b_logp = torch.from_numpy(logps.reshape(-1))
        b_adv = torch.from_numpy(adv.reshape(-1))
        b_ret = torch.from_numpy(ret.reshape(-1))
        b_adv = (b_adv - b_adv.mean()) / (b_adv.std() + 1e-8)

        n = b_obs.shape[0]
        for _ in range(EPOCHS):
            perm = torch.randperm(n)
            for i in range(0, n, MINIBATCH):
                idx = perm[i:i + MINIBATCH]
                dist = torch.distributions.Categorical(logits=actor(b_obs[idx]))
                ratio = torch.exp(dist.log_prob(b_act[idx]) - b_logp[idx])
                pg = -torch.min(ratio * b_adv[idx], torch.clamp(ratio, 1 - CLIP, 1 + CLIP) * b_adv[idx]).mean()
                vl = ((critic(b_obs[idx]).squeeze(-1) - b_ret[idx]) ** 2).mean()
                loss = pg + VF_COEF * vl - ENT_COEF * dist.entropy().mean()
                opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(list(actor.parameters()) + list(critic.parameters()), 0.5)
                opt.step()

        mix = np.bincount(acts.ravel(), minlength=W.N_ACTIONS) / acts.size
        STATUS["reward_history"].append(round(float(rews.mean()), 5))
        if update % 300 == 0 or update == updates - 1:
            # Live weights for the status website, in their own file (too big for the progress file)
            r2 = lambda t: [[round(float(v), 2) for v in row] for row in t.detach().numpy()]
            r2b = lambda t: [round(float(v), 2) for v in t.detach()]
            os.makedirs(os.path.join(OUT, "models"), exist_ok=True)
            with open(os.path.join(OUT, "models", "live_brain.json"), "w") as lf:
                json.dump({"update": update + 1, "W1": r2(actor.l1.weight), "b1": r2b(actor.l1.bias),
                           "W2": r2(actor.l2.weight), "b2": r2b(actor.l2.bias),
                           "W3": r2(actor.l3.weight), "b3": r2b(actor.l3.bias)}, lf, separators=(",", ":"))
            STATUS["live_weights_update"] = update + 1
        STATUS["sim_minutes"] = (update + 1) * ENVS * ROLLOUT * 3  # simulated Pip-minutes in this run
        write_status(state="training", update=update + 1, elapsed_s=round(time.time() - start),
                     action_mix=[round(float(m), 4) for m in mix])
        if update % 10 == 0 or update == updates - 1:
            print(f"update {update:4d}  avg reward/step {rews.mean():+.4f}  "
                  f"{time.time() - start:5.0f}s", flush=True)
    return actor, critic


def evaluate(actor, steps=720, envs=96):
    """Average reward over the same fixed set of worlds (higher = happier Pip). Used to make sure
    a new brain is at least as good as the old one before replacing it."""
    rng = np.random.default_rng(4242)
    world = W.World(envs, rng, episode_steps=10 ** 9)
    g = torch.Generator().manual_seed(4242)
    total = 0.0
    with torch.no_grad():
        for _ in range(steps):
            se = world.senses()
            W.observe(world.st, se)
            x = torch.from_numpy(W.features(world.st, se, world.traits).astype(np.float32))
            a = torch.multinomial(torch.softmax(actor(x), -1), 1, generator=g).squeeze(1).numpy()
            W.act(world.st, se, world.traits, a)
            total += float(W.reward(world.st, world.traits, a).mean())
            world.advance(a)
    return total / steps


# ---------------------------------------------------------------- export

def c_array(name, t):
    flat = (t.detach().numpy() if hasattr(t, "detach") else np.asarray(t)).astype(np.float32).ravel()
    body = ",".join(f"{v:.7g}f" for v in flat)
    return f"static const float {name}[{flat.size}] = {{{body}}};\n"


def quantize_rows(w):
    """8-bit weights: each row gets its own scale so its biggest weight becomes +-127.
    4x smaller than 32-bit floats, which leaves room for a much bigger brain."""
    w = w.detach().numpy().astype(np.float32)
    scale = np.maximum(np.abs(w).max(axis=1), 1e-8) / 127.0
    q = np.clip(np.round(w / scale[:, None]), -127, 127).astype(np.int8)
    return q, scale.astype(np.float32)


def int8_array(name, q):
    flat = q.ravel()
    return f"static const int8_t {name}[{flat.size}] = {{" + ",".join(str(int(v)) for v in flat) + "};\n"


def quantized_copy(actor):
    """The actor with layers 1-2 replaced by exactly what the board will use (8-bit)."""
    qa = Actor()
    qa.load_state_dict(actor.state_dict())
    with torch.no_grad():
        for layer in (qa.l1, qa.l2):
            q, sc = quantize_rows(layer.weight)
            layer.weight.copy_(torch.from_numpy(q.astype(np.float32) * sc[:, None]))
    return qa


BRAIN_GEN = 1


def export_header(actor, path):
    with open(path, "w") as f:
        f.write("// Pip's trained brain. GENERATED by training/train.py - do not edit by hand.\n")
        f.write(f"#define PIP_BRAIN_VERSION {BRAIN_GEN}\n")
        f.write("#pragma once\n#include <math.h>\n#include <stdint.h>\n\n")
        f.write(f"#define PIP_N_IN {W.N_FEATURES}\n#define PIP_N_HID {HIDDEN}\n#define PIP_N_OUT {W.N_ACTIONS}\n\n")
        # Layers 1 and 2: 8-bit weights + one scale per neuron. Layer 3 stays 32-bit,
        # because Pip keeps learning that layer on the board.
        for name, layer in [("1", actor.l1), ("2", actor.l2)]:
            q, sc = quantize_rows(layer.weight)
            f.write(int8_array(f"PIP_W{name}Q", q))   # [out][in]
            f.write(c_array(f"PIP_W{name}S", sc))
            f.write(c_array(f"PIP_B{name}", layer.bias))
        f.write(c_array("PIP_W3", actor.l3.weight))
        f.write(c_array("PIP_B3", actor.l3.bias))
        f.write("""
static void pip_dense(const float *w, const float *b, const float *in, int nIn, int nOut,
                      float *out, int useTanh) {
  for (int o = 0; o < nOut; o++) {
    float s = b[o];
    for (int i = 0; i < nIn; i++) s += w[o * nIn + i] * in[i];
    out[o] = useTanh ? tanhf(s) : s;
  }
}

// Same, with 8-bit weights: weight = q * scale[row]
static void pip_dense_q(const int8_t *q, const float *scale, const float *b, const float *in, int nIn, int nOut,
                        float *out, int useTanh) {
  for (int o = 0; o < nOut; o++) {
    float acc = 0;
    const int8_t *row = q + o * nIn;
    for (int i = 0; i < nIn; i++) acc += (float)row[i] * in[i];
    float s = b[o] + scale[o] * acc;
    out[o] = useTanh ? tanhf(s) : s;
  }
}

// Layers 1-2: senses/feelings in, the last hidden layer out.
static void pip_hidden(const float *in, float *h2) {
  float h1[PIP_N_HID];
  pip_dense_q(PIP_W1Q, PIP_W1S, PIP_B1, in, PIP_N_IN, PIP_N_HID, h1, 1);
  pip_dense_q(PIP_W2Q, PIP_W2S, PIP_B2, h1, PIP_N_HID, PIP_N_HID, h2, 1);
}

// Run the whole brain: senses/feelings in, one score (logit) per action out.
static void pip_brain(const float *in, float *logits) {
  float h2[PIP_N_HID];
  pip_hidden(in, h2);
  pip_dense(PIP_W3, PIP_B3, h2, PIP_N_HID, PIP_N_OUT, logits, 0);
}
""")


def record_trajectory(actor, path, steps=300):
    """A single Pip's run, so the C code can replay it and prove it matches."""
    rng = np.random.default_rng(123)
    world = W.World(1, rng, episode_steps=10 ** 9)
    world.has_orient[:] = 1
    world.orient[:] = 1
    with open(path, "w") as f:
        tr = world.traits[0]
        f.write(" ".join(f"{v:.9g}" for v in tr) + "\n")
        s = world.st
        f.write(" ".join(f"{getattr(s, n)[0]:.9g}" for n in W.NEEDS) + "\n")
        f.write(f"{steps}\n")
        for _ in range(steps):
            se = world.senses()
            W.observe(world.st, se)
            x = W.features(world.st, se, world.traits).astype(np.float32)
            with torch.no_grad():
                logits = actor(torch.from_numpy(x))[0].numpy()
            a = np.array([int(np.argmax(logits))])
            W.act(world.st, se, world.traits, a)
            rew = float(W.reward(world.st, world.traits, a)[0])
            world.advance(a)
            senses = [se["temp"][0], se["humidity"][0], se["hour"][0], se["sound"][0], se["battery"][0],
                      se["charging"][0], int(se["touched"][0]), se["orient"][0]]
            after = [getattr(world.st, n)[0] for n in W.NEEDS + W.EMOTIONS]
            f.write(" ".join(f"{v:.9g}" for v in senses) + f" {a[0]} "
                    + " ".join(f"{v:.9g}" for v in after) + " "
                    + " ".join(f"{v:.9g}" for v in logits) + f" {rew:.9g}\n")


def personality_report(actor, path):
    """Show that different personalities really behave differently."""
    people = {
        "Curious explorer": [0.95, 0.4, 0.2, 0.7, 0.4],
        "Playful goofball": [0.4, 0.95, 0.2, 0.6, 0.5],
        "Lazy napper": [0.2, 0.3, 0.95, 0.5, 0.4],
        "Shy scaredy-cat": [0.4, 0.4, 0.5, 0.05, 0.5],
        "Cuddly sweetheart": [0.3, 0.5, 0.4, 0.5, 0.95],
    }
    lines = ["# How Pip's personality changes its behaviour\n",
             "Each row is one personality living 3 simulated days in the same kinds of rooms. "
             "Numbers are the % of time spent on each action.\n",
             "| Personality | " + " | ".join(W.ACTIONS) + " |",
             "|---|" + "---|" * W.N_ACTIONS]
    rows = []
    for name, traits in people.items():
        rng = np.random.default_rng(99)
        world = W.World(64, rng, episode_steps=10 ** 9)
        world.traits[:] = traits
        counts = np.zeros(W.N_ACTIONS)
        for _ in range(1440):
            se = world.senses()
            W.observe(world.st, se)
            x = W.features(world.st, se, world.traits).astype(np.float32)
            with torch.no_grad():
                a = torch.distributions.Categorical(logits=actor(torch.from_numpy(x))).sample().numpy()
            W.act(world.st, se, world.traits, a)
            world.advance(a)
            counts += np.bincount(a, minlength=W.N_ACTIONS)
        pct = 100 * counts / counts.sum()
        lines.append(f"| {name} | " + " | ".join(f"{p:.0f}" for p in pct) + " |")
        rows.append({"name": name, "traits": traits, "pct": [round(float(p), 1) for p in pct]})
    write_status(personalities={"actions": W.ACTIONS, "rows": rows})
    text = "\n".join(lines) + "\n"
    with open(path, "w") as f:
        f.write(text)
    print(text)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    try:  # night-by-night history from the previous run (downloaded by the workflow)
        prev = json.load(open(os.path.join(OUT, "prev_status.json")))
        STATUS["history"] = prev.get("history", [])[-60:]
        STATUS["totals"] = prev.get("totals", {})
    except Exception:
        STATUS["history"] = []
    write_status(state="training")
    ck = load_checkpoint()
    old_ck = ck  # the version to compare against (and count from)
    if ck and os.environ.get("PIP_FRESH_BRAIN") == "1":
        print("Retraining the brain from scratch (rules changed), comparing against the old one", flush=True)
        ck = None
    prev_gen = old_ck["gen"] if old_ck else 0  # keep counting versions even when the brain's shape changed and it restarts
    if not ck and os.path.exists(CKPT_IN):
        try:
            prev_gen = int(torch.load(CKPT_IN, map_location="cpu").get("gen", 0))
        except Exception:
            pass
    write_status(mode=("grown" if ck.get("grown") else "continue") if ck else ("fresh brain" if old_ck else ("new shape" if prev_gen else "scratch")),
                 from_version=ck["gen"] if ck else prev_gen)
    actor, critic = train(ck)
    # Never reuse a version number, even after going back to an older version
    gen = status_file.next_version(os.path.join(OUT, "prev_status.json"), "brain_version", ck["gen"] if ck else prev_gen)
    # Keep the new brain only if it scores better than the old one (same test worlds, current rules)
    new_score = evaluate(actor)
    kept = "new"
    if old_ck:
        old = Actor()
        old.load_state_dict(old_ck["actor"])
        old_score = evaluate(old)
        print(f"test score: old brain {old_score:.4f}, new brain {new_score:.4f}", flush=True)
        if not new_score > old_score:  # no "close enough": small losses would add up run after run
            kept = "old"
            actor.load_state_dict(old_ck["actor"])
            critic.load_state_dict(old_ck["critic"])
            gen, new_score = old_ck["gen"], old_score
        write_status(old_score=round(old_score, 4))
    BRAIN_GEN = gen
    write_status(state="testing", brain_version=gen, kept=kept, score=round(new_score, 4))
    os.makedirs(os.path.join(OUT, "ckpt"), exist_ok=True)
    torch.save({"actor": actor.state_dict(), "critic": critic.state_dict(),
                "gen": gen, "score": new_score}, os.path.join(OUT, "ckpt", "brain.pt"))
    export_header(actor, os.path.join(ROOT, "PipAI", "pip_brain.h"))
    board_actor = quantized_copy(actor)  # exactly what runs on the board (8-bit layers 1-2)
    record_trajectory(board_actor, os.path.join(OUT, "trajectory.txt"))
    personality_report(board_actor, os.path.join(OUT, "report.md"))
    write_status(board_score=round(evaluate(board_actor), 4))  # how much the 8-bit squeeze costs
    torch.save(actor.state_dict(), os.path.join(OUT, "actor.pt"))
    try:  # if the voice is still going, say so
        voice_busy = json.load(open(STATUS_PATH)).get("voice", {}).get("state") in ("starting", "training")
    except Exception:
        voice_busy = False
    write_status(state="voice" if voice_busy else "trained")
