"""The judge calibration set: the known-bad controls and the human labels.

Kept beside the data rather than inside `evals/graders/` because this package holds the
*inputs* to calibration — the planted answers and the scores a person wrote — while
`evals.graders.calibration` holds the statistics computed over them. The human labels are
the one artifact in this repository that nothing can regenerate.
"""
