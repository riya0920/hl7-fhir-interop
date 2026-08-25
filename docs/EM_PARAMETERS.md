# Estimating the matching parameters from the data

The gap list said: *"`m` and `u` are supplied or estimated from a reference
population; the usual approach with no labelled pairs is EM on the unlabelled
comparison vectors, and it is absent."*

It is present now. Two questions came with it, and **only the second one
matters to a patient**.

## 1. Can EM recover planted parameters with no labels?

Parameters are planted, comparison vectors are generated from them, the labels
are thrown away, and EM is asked to get them back.

| field | m true | m est | u true | u est |
|---|---|---|---|---|
| `last_name` | 0.9200 | 0.9209 | 0.0200 | 0.0172 |
| `first_name` | 0.8800 | 0.8674 | 0.0500 | 0.0521 |
| `birth_date` | 0.9500 | 0.9624 | 0.0010 | 0.0007 |
| `sex` | 0.9800 | 0.9807 | 0.5000 | 0.5049 |
| `postal_code` | 0.8500 | 0.8692 | 0.0300 | 0.0312 |

Match prior: **0.150** true against **0.147** estimated. Worst absolute error
across all ten parameters: **0.0192**, converged in 14 iterations.

## 2. Does it match any better?

Recovering a parameter beautifully and then linking exactly the same records is
a result about EM, not about the MPI. So: a population with a **known**
duplicate structure and realistic corruption — typos, stale postcodes, missing
fields — with EM seeing only the comparison vectors and never the person ids.
The labels are used **only to score the outcome**.

| | default | EM + **old** thresholds | EM + **FS** thresholds |
|---|---|---|---|
| true links | 136 | 143 | 148 |
| false links | 0 | 0 | 0 |
| precision | 1.0000 | 1.0000 | 1.0000 |
| recall | 0.8553 | 0.8994 | 0.9308 |

### The two-arm comparison was misleading, and that is the finding

The middle column looks like *EM is worse* -- recall falls about 20 points. It
is not. **A Fellegi-Sunter threshold is a number of BITS of log-likelihood
ratio, and that ratio is computed from `m` and `u`.** Re-estimating the
parameters moves every score, so a cut-off calibrated for the old parameters
lands somewhere else entirely on the new curve.

Thresholds belong to the parameters. `em.thresholds_for` does what the
framework actually prescribes: choose the two cut-offs to **bound the two error
rates**, using the fitted model to supply the probabilities. With that, EM buys
what it was supposed to buy.

The asymmetry is unchanged and deliberate -- a false link is a patient-safety
event and a false non-link fragments a chart, so the two rates stay separate
arguments rather than one number.

## Three things that go wrong, and are handled

**Label switching.** Nothing in the likelihood says which latent class is
"match" — swapping the two classes and their parameters gives an *identical*
fit. Roughly half of all runs would otherwise return `m` and `u` the wrong way
round, and the matcher would then score agreement as evidence **against** a
match. The fix is to insist afterwards that the match class is the one that
agrees more.

**Missing is not disagreement.** A blank field drops out of that pair's
likelihood and that field's update, rather than counting as a zero. Counting it
as disagreement punishes incomplete records, which are exactly the ones an MPI
most needs to match.

**Degenerate solutions.** A field that always agrees drives `m` to 1 and
`log(m/u)` to infinity, so one field silently becomes the whole score.
Parameters are clamped, and `sanity()` reports anything pinned at the clamp.

### A note on the sanity check

The first version of `sanity()` flagged any `u` below `10 × EPS` and duly cried
wolf on `birth_date`, whose true `u` really is about 0.001 — agreement on a
full date of birth between two random people *is* that rare, and that is the
whole reason the field carries weight. A check that fires on a correct fit
trains people to ignore it. It now tests for being **at** the clamp, not merely
small.

## What this assumes, and it is not true

**Conditional independence within class.** First name and sex are correlated;
postal code and surname are correlated through families and neighbourhoods. The
model does not know that, and the usual consequence is **over-confident
scores** — correlated agreements counted as independent evidence.

Real deployments use a latent class model with interaction terms, or Winkler's
conditional-dependence variants. This does not. It is the standard baseline, a
large improvement on a hard-coded constant, and the limitation is stated here
rather than discovered later.
