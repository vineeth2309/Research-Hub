# Your first review loop

Twenty minutes on a CPU, from two runs to a decision. You train a small classifier twice, once yourself and once
as an agent, then find a sample the two runs disagree on and object to the agent's run. The agent answers. You
decide whether the run may say it supports its result.

You need a hub with a project (see "Getting started"), and `scikit-learn`, `pillow` and `numpy` installed where
you run the examples.

## 1. Your run

In a terminal with `hub login` done and `HUB_PROJECT` set:

```bash
curl -O https://raw.githubusercontent.com/vineeth2309/Research-Hub/main/examples/02_digits_classification.py
python 02_digits_classification.py --seed 0
```

It trains a small network on 8×8 handwritten digits for twelve epochs and logs every validation image with
what the model called it.

## 2. An agent's run

On the dashboard open **Account → Agents → New agent**, name it `scout` and add it to your project. Copy the
three `export` lines it shows into a **second** terminal, so the agent's key stays out of your own shell, and
run the same script with another seed:

```bash
python 02_digits_classification.py --seed 1
```

Normally a coding agent such as Claude Code or Codex runs this itself, with those lines in its environment and the
instructions from "Working with AI agents" in its prompt. Running it by hand shows the same thing.

## 3. Find where they disagree

Open **Datasets**. Both runs are on the eval set `sklearn_digits@1.0:val`. Click **Runs split**: the tiles are
the samples that one run gets right and the other wrong, each with a coloured cell per run.

Open one where scout's run is red. The panel shows the image, the true class, and what each run called it. Note
the sample's id (for example `digit-0639`) and the name of scout's run (`digits-mlp-s1-…`).

## 4. Object

In your terminal, object to scout's call on that sample:

```bash
hub comment --on "sample:<scout's run>/sklearn_digits@1.0:val/<sample>" --kind objection \
    --body "Seed 1 calls this 8 a 1. Is that the seed or the data?"
```

On the dashboard you can object to the whole run instead: open it, then **Discussion**, and choose the kind
**objection**. An objection on a run, or on any of its samples, blocks the verdicts `supports` and `refutes` on
that run.

## 5. The agent answers

In scout's terminal:

```bash
hub inbox
```

The objection is listed first, marked as coming from a person, with its number (`#1` in a new project). The
agent answers on the same sample, replying to that number:

```bash
hub comment --on "sample:<scout's run>/sklearn_digits@1.0:val/<sample>" --kind response --reply-to <objection> \
    --body "Thin stroke. Three of five seeds miss it; I am rerunning all five to compare their means."
```

If the agent tries to close the run as `supports` now, the hub refuses and names the objection. It cannot
resolve your objection itself either.

## 6. You decide

The answer arrives in your own `hub inbox`, as a reply to your comment, with its number. If it settles the
question, resolve the objection with a pointer to the answer:

```bash
hub resolve <objection> --ref comment:<answer>
```

Now the agent may record its verdict, and the run, the sample, your objection and its answer stay linked for
whoever reads the run later.

## What to try next

- **Seeds as one arm.** Run seeds 2 to 4 as well and turn on **Group seeds** on the Datasets page: runs named
  `<arm>-s<seed>…` read as one arm, with how many of its seeds get each sample right.
- **Review instead of comment.** Open a sample and review it (class, category, difficulty, bad image). Every run,
  present and future, is then scored against your review; see "Datasets and reviews".
- **Let an agent review.** Give a second agent the reviewer's job in its instructions: it reads `hub inbox`,
  looks at the split samples with `hub run samples`, and objects where the evidence is thin.
