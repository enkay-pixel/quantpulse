# Does outside information add skill?

**In short:** not resolved, for both kinds. Adding how much a company's Wikipedia article was read,
or how strongly a stock moves with the dollar, oil, gold and US interest rates, did not measurably
change how well the model ranks stocks across seven markets from 2021 to 2026. This does not show
that they are useless: the test could not tell what they did from noise. The smallest effect it
could have resolved was 0.0057 IC for attention and 0.0131 IC for exposures. Neither is proposed as
a model input, and nothing in production changes.

This is the result of a [pre-registered study](../specs/outside-information.md). Its rules were
merged to `main` before it ran, under [How to measure things here](../measurement.md), and it was
run once.

## The run

| | |
|---|---|
| Command | `quantpulse outside-info --as-of 2026-12-11`, with the registered output folder |
| Commit | `a00c238`, the merge that holds the spec, its tests and its code |
| Data | bars, page views and factor bars to 2026-12-11 |
| Ran | 2026-12-17, 09:31 to 09:49 SAST (1,070 seconds), exit 0, first attempt |
| Size | 482 forward windows of 21 sessions in 69 months; 4,820 fits (2 seeds × 5 arms) |
| Origins | XNYS 68, XJSE 68, XLON 69, XETR 69, XPAR 70, XSWX 68, XAMS 70 |
| Evidence folder | `outside-information-asof-2026-12-11` (`summary.csv`, `cells.csv`, `run.log`, inputs) |

The result tables below are copied from `summary.csv` and rounded. The error ratios, the two-error
ranges, the "what it would take" multiples and the label counts are computed from its unrounded
values. Each mean is a difference in IC between two fits that share rows, labels, parameters and
seed: the arm with the extra columns minus `base`, the production columns.

## The answer: the pooled rows

The forward IC rows decide. The holdout IC rows show what the promotion gate would see and decide
nothing.

| group | measure | label | mean | error | t | first half | second half | smallest resolvable |
|---|---|---|---|---|---|---|---|---|
| attention | forward IC | not resolved | +0.0029 | 0.0028 | +1.02 | +0.0016 | +0.0041 | 0.0057 |
| attention | holdout IC | not resolved | +0.0004 | 0.0010 | +0.44 | +0.0014 | −0.0005 | 0.0019 |
| exposures | forward IC | not resolved | −0.0030 | 0.0065 | −0.46 | +0.0017 | −0.0076 | 0.0131 |
| exposures | holdout IC | not resolved | −0.0040 | 0.0035 | −1.15 | +0.0020 | −0.0099 | 0.0070 |

- **Attention** leans positive in both halves, but its mean is about one standard error from zero.
  The mean plus or minus two errors runs from −0.0028 to +0.0086.
- **Exposures** lean negative, at half a standard error, and their halves disagree in sign. The
  same range runs from −0.0161 to +0.0100.

## The negative controls

Each group's placebo adds the same columns, shuffled among the stocks of a date. It should do
nothing, so a placebo "shown to help" would have made the evaluation suspect.

| group | measure | label | mean | error | t | first half | second half | smallest resolvable |
|---|---|---|---|---|---|---|---|---|
| attention | forward IC | not resolved | +0.0003 | 0.0021 | +0.15 | +0.0020 | −0.0013 | 0.0043 |
| attention | holdout IC | not resolved | +0.0009 | 0.0008 | +1.15 | +0.0006 | +0.0012 | 0.0016 |
| exposures | forward IC | not resolved | +0.0005 | 0.0020 | +0.25 | −0.0013 | +0.0023 | 0.0040 |
| exposures | holdout IC | not resolved | −0.0001 | 0.0010 | −0.10 | +0.0010 | −0.0012 | 0.0020 |

Both controls are clean: neither is shown to help, on either measure. Only a pooled forward IC
control "shown to help" would have switched a group's comparison from `base` to its placebo. Neither
was, so every row here is against `base`.

## How much the markets move together

The spec asks for the ratio of the two errors whenever the cross-correlation is above 0, which it is
in five of these eight pooled rows. The label uses the larger of the two errors, so it already allows
for it.

| group | role | measure | months error | independent error | ratio | cross-correlation | in favour | lag-1 autocorr |
|---|---|---|---|---|---|---|---|---|
| attention | group | forward IC | 0.0028 | 0.0024 | 1.19 | +0.047 | 244/482 | +0.08 |
| attention | placebo | forward IC | 0.0021 | 0.0019 | 1.10 | +0.034 | 231/482 | −0.08 |
| exposures | group | forward IC | 0.0065 | 0.0058 | 1.12 | +0.056 | 236/482 | +0.21 |
| exposures | placebo | forward IC | 0.0019 | 0.0020 | 0.93 | −0.016 | 232/482 | −0.05 |
| attention | group | holdout IC | 0.0007 | 0.0010 | 0.72 | −0.057 | 233/482 | +0.02 |
| attention | placebo | holdout IC | 0.0007 | 0.0008 | 0.93 | +0.011 | 252/482 | −0.05 |
| exposures | group | holdout IC | 0.0035 | 0.0034 | 1.04 | +0.033 | 215/482 | +0.59 |
| exposures | placebo | holdout IC | 0.0008 | 0.0010 | 0.79 | −0.028 | 246/482 | −0.07 |

On forward IC, the measured error is 19% larger for attention, and 12% larger for exposures, than if
the markets were independent. On holdout IC it is 4% larger for exposures and smaller for attention.
No label in the table would have changed under the smaller error.

## Against what was expected

The spec wrote its expectation before the run: both groups "not resolved". That is what came back.
It gave two reasons. Published work finds that attention pushes prices up for a few weeks and then
reverses, so its sign at 21 days is unclear. Exposures describe risk, which helps a ranking only if
factor moves persist or the model finds interactions. This run supports neither reason in
particular; it only fails to contradict them.

## What it would take to resolve

The error shrinks with the square root of the number of months. If the true effects were exactly
the means measured here, reaching t 2.0 at the same noise would take:

- **attention:** about 3.8 times as many months, roughly 22 years of the same seven markets;
- **exposures:** about 19 times as many, over a century.

Waiting is therefore not a plan for either. More markets would also narrow the error, as long as
they move as independently as these seven did. Both figures take a noisy mean at face value, so
they are orders of magnitude and not forecasts.

## What follows

This is the spec's "not resolved" outcome:

- Neither group is proposed as a feature, for any market.
- The same period is not re-run with different definitions. A new definition is a new
  pre-registration and a new test, preferably on a period this run has not read.
- Any later proposal to adopt outside information needs its own spec, and is the owner's decision
  after the [shadow verdict](shadow-run.md).

## Per market (exploratory)

The spec labels every per-market row exploratory: none can change a group's label, and none is a
reason to pick a market. The shuffled columns show why. Of the 28 per-market placebo rows, which
hold no information, three still earned a label: one "shown to help" and two "shown to hurt". Of the
28 group rows, five did: one "shown to help" and four "shown to hurt". Only one of those five is on
forward IC: exposures on Amsterdam, "shown to hurt".

On London and Xetra the exposures' holdout labels (helps, hurts) are matched by their own placebo's,
in the same direction, though the placebo's means are smaller.

Read the holdout rows with extra care, because successive holdouts share most of their days. The
exposures' per-market holdout differences have a lag-1 autocorrelation of 0.41 to 0.77. As a check
outside the test, the error was allowed to span up to 15 origins instead of 3. The exposures' three
holdout labels stay beyond t 2 (London +2.9, Xetra −2.6, Paris −3.5), and attention on Xetra ends
just short of it (−1.98). The registered labels are the ones in the tables.

### Attention, forward IC

| market | role | label | mean | error | t | first half | second half | smallest resolvable | in favour |
|---|---|---|---|---|---|---|---|---|---|
| XNYS | group | not resolved | +0.0052 | 0.0047 | +1.10 | +0.0014 | +0.0089 | 0.0094 | 33/68 |
| XJSE | group | not resolved | −0.0009 | 0.0067 | −0.14 | −0.0058 | +0.0039 | 0.0135 | 34/68 |
| XLON | group | not resolved | +0.0080 | 0.0077 | +1.05 | +0.0098 | +0.0064 | 0.0153 | 40/69 |
| XETR | group | not resolved | +0.0059 | 0.0065 | +0.91 | +0.0048 | +0.0070 | 0.0130 | 34/69 |
| XPAR | group | not resolved | −0.0023 | 0.0030 | −0.77 | −0.0019 | −0.0027 | 0.0060 | 33/70 |
| XSWX | group | not resolved | −0.0063 | 0.0068 | −0.92 | −0.0059 | −0.0066 | 0.0137 | 34/68 |
| XAMS | group | not resolved | +0.0088 | 0.0073 | +1.21 | +0.0118 | +0.0058 | 0.0146 | 36/70 |
| XNYS | placebo | not resolved | +0.0020 | 0.0041 | +0.50 | −0.0022 | +0.0063 | 0.0082 | 34/68 |
| XJSE | placebo | not resolved | −0.0043 | 0.0059 | −0.73 | −0.0039 | −0.0048 | 0.0119 | 31/68 |
| XLON | placebo | not resolved | +0.0040 | 0.0060 | +0.66 | +0.0026 | +0.0052 | 0.0120 | 41/69 |
| XETR | placebo | not resolved | +0.0019 | 0.0046 | +0.41 | +0.0057 | −0.0019 | 0.0093 | 34/69 |
| XPAR | placebo | shown to hurt | −0.0055 | 0.0023 | −2.43 | −0.0012 | −0.0099 | 0.0045 | 22/70 |
| XSWX | placebo | not resolved | +0.0023 | 0.0067 | +0.34 | +0.0067 | −0.0021 | 0.0135 | 33/68 |
| XAMS | placebo | not resolved | +0.0030 | 0.0049 | +0.61 | +0.0087 | −0.0027 | 0.0098 | 36/70 |

### Attention, holdout IC

| market | role | label | mean | error | t | first half | second half | smallest resolvable | in favour |
|---|---|---|---|---|---|---|---|---|---|
| XNYS | group | not resolved | +0.0006 | 0.0024 | +0.25 | +0.0021 | −0.0009 | 0.0049 | 33/68 |
| XJSE | group | not resolved | +0.0034 | 0.0032 | +1.07 | +0.0046 | +0.0021 | 0.0063 | 38/68 |
| XLON | group | not resolved | +0.0055 | 0.0038 | +1.47 | +0.0114 | −0.0002 | 0.0075 | 35/69 |
| XETR | group | shown to hurt | −0.0053 | 0.0023 | −2.35 | −0.0029 | −0.0076 | 0.0045 | 21/69 |
| XPAR | group | not resolved | −0.0019 | 0.0018 | −1.00 | −0.0044 | +0.0007 | 0.0037 | 33/70 |
| XSWX | group | not resolved | +0.0010 | 0.0021 | +0.47 | −0.0016 | +0.0036 | 0.0043 | 36/68 |
| XAMS | group | not resolved | +0.0004 | 0.0016 | +0.24 | +0.0009 | −0.0001 | 0.0032 | 37/70 |
| XNYS | placebo | not resolved | +0.0001 | 0.0015 | +0.07 | −0.0005 | +0.0007 | 0.0030 | 32/68 |
| XJSE | placebo | not resolved | −0.0020 | 0.0028 | −0.71 | −0.0019 | −0.0021 | 0.0056 | 28/68 |
| XLON | placebo | not resolved | +0.0043 | 0.0029 | +1.47 | +0.0077 | +0.0010 | 0.0059 | 42/69 |
| XETR | placebo | not resolved | +0.0009 | 0.0018 | +0.51 | +0.0014 | +0.0005 | 0.0037 | 39/69 |
| XPAR | placebo | not resolved | +0.0005 | 0.0011 | +0.45 | −0.0005 | +0.0016 | 0.0023 | 38/70 |
| XSWX | placebo | not resolved | −0.0014 | 0.0017 | −0.81 | −0.0029 | +0.0001 | 0.0034 | 29/68 |
| XAMS | placebo | not resolved | +0.0034 | 0.0022 | +1.53 | +0.0013 | +0.0056 | 0.0045 | 44/70 |

### Exposures, forward IC

| market | role | label | mean | error | t | first half | second half | smallest resolvable | in favour |
|---|---|---|---|---|---|---|---|---|---|
| XNYS | group | not resolved | +0.0050 | 0.0138 | +0.36 | +0.0033 | +0.0066 | 0.0275 | 34/68 |
| XJSE | group | not resolved | −0.0002 | 0.0176 | −0.01 | +0.0080 | −0.0084 | 0.0352 | 33/68 |
| XLON | group | not resolved | +0.0073 | 0.0134 | +0.54 | +0.0206 | −0.0057 | 0.0268 | 39/69 |
| XETR | group | not resolved | −0.0051 | 0.0164 | −0.31 | +0.0028 | −0.0128 | 0.0328 | 36/69 |
| XPAR | group | not resolved | −0.0029 | 0.0088 | −0.33 | −0.0006 | −0.0051 | 0.0177 | 32/70 |
| XSWX | group | not resolved | +0.0106 | 0.0167 | +0.64 | +0.0316 | −0.0104 | 0.0333 | 39/68 |
| XAMS | group | shown to hurt | −0.0386 | 0.0191 | −2.03 | −0.0588 | −0.0185 | 0.0381 | 23/70 |
| XNYS | placebo | not resolved | −0.0027 | 0.0057 | −0.47 | −0.0109 | +0.0056 | 0.0114 | 30/68 |
| XJSE | placebo | not resolved | −0.0017 | 0.0064 | −0.27 | −0.0022 | −0.0012 | 0.0127 | 29/68 |
| XLON | placebo | not resolved | +0.0049 | 0.0046 | +1.06 | +0.0018 | +0.0078 | 0.0092 | 35/69 |
| XETR | placebo | not resolved | +0.0093 | 0.0054 | +1.71 | +0.0096 | +0.0090 | 0.0109 | 40/69 |
| XPAR | placebo | not resolved | −0.0026 | 0.0035 | −0.74 | −0.0001 | −0.0051 | 0.0070 | 32/70 |
| XSWX | placebo | not resolved | +0.0007 | 0.0049 | +0.15 | −0.0042 | +0.0057 | 0.0099 | 34/68 |
| XAMS | placebo | not resolved | −0.0017 | 0.0060 | −0.29 | −0.0009 | −0.0025 | 0.0119 | 32/70 |

### Exposures, holdout IC

| market | role | label | mean | error | t | first half | second half | smallest resolvable | in favour |
|---|---|---|---|---|---|---|---|---|---|
| XNYS | group | not resolved | +0.0001 | 0.0073 | +0.01 | +0.0230 | −0.0229 | 0.0146 | 32/68 |
| XJSE | group | not resolved | −0.0035 | 0.0105 | −0.33 | −0.0213 | +0.0143 | 0.0211 | 33/68 |
| XLON | group | shown to help | +0.0251 | 0.0081 | +3.09 | +0.0333 | +0.0172 | 0.0163 | 50/69 |
| XETR | group | shown to hurt | −0.0312 | 0.0092 | −3.41 | −0.0187 | −0.0434 | 0.0183 | 17/69 |
| XPAR | group | shown to hurt | −0.0093 | 0.0027 | −3.44 | −0.0069 | −0.0116 | 0.0054 | 20/70 |
| XSWX | group | not resolved | +0.0034 | 0.0105 | +0.33 | +0.0376 | −0.0307 | 0.0209 | 33/68 |
| XAMS | group | not resolved | −0.0171 | 0.0112 | −1.52 | −0.0392 | +0.0050 | 0.0225 | 30/70 |
| XNYS | placebo | not resolved | +0.0028 | 0.0017 | +1.58 | +0.0032 | +0.0024 | 0.0035 | 42/68 |
| XJSE | placebo | not resolved | −0.0029 | 0.0028 | −1.04 | −0.0065 | +0.0007 | 0.0056 | 27/68 |
| XLON | placebo | shown to help | +0.0074 | 0.0033 | +2.24 | +0.0147 | +0.0002 | 0.0066 | 42/69 |
| XETR | placebo | shown to hurt | −0.0055 | 0.0019 | −2.87 | −0.0072 | −0.0037 | 0.0038 | 30/69 |
| XPAR | placebo | not resolved | −0.0006 | 0.0021 | −0.31 | +0.0004 | −0.0017 | 0.0041 | 39/70 |
| XSWX | placebo | not resolved | −0.0036 | 0.0035 | −1.03 | +0.0004 | −0.0076 | 0.0070 | 27/68 |
| XAMS | placebo | not resolved | +0.0008 | 0.0028 | +0.28 | +0.0017 | −0.0001 | 0.0056 | 39/70 |

## What this does not establish

- **That outside information is useless.** Effects inside the ranges given with the pooled rows
  remain possible, in either direction.
- **Anything about other definitions.** It tested one attention ratio, from English Wikipedia only,
  and four exposures at one horizon. News text, its tone and earnings surprises were out of scope.
- **Anything about tuned models.** Every arm used the fixed default parameters, not the weekly
  tuner's.
