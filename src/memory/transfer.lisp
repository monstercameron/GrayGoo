;;;; src/memory/transfer.lisp — Transfer-gate evidence (bootstrap stub).
;;;;
;;;; Plan reference: plan.md §29-30. A patch becomes a skill only after
;;;; reuse on independent tasks: minimum 3 reuses, no severe regressions,
;;;; held-out success at or above baseline.

(in-package :evo.transfer)

(defstruct (transfer-evidence
            (:constructor %make-transfer-evidence))
  "Independent reuse count, deltas, and regression flags."
  (reuse-count 0 :type integer)
  (success-delta 0 :type number)
  (token-delta 0 :type number)
  (severe-regressions 0 :type integer))

(defun make-transfer-evidence (&key reuse-count success-delta token-delta
                                     severe-regressions)
  "Construct a transfer-evidence record."
  (%make-transfer-evidence
   :reuse-count (or reuse-count 0)
   :success-delta (or success-delta 0)
   :token-delta (or token-delta 0)
   :severe-regressions (or severe-regressions 0)))

(defun transfer-green-p (evidence &key (min-reuse 3)
                                       (min-success-delta 0)
                                       (max-token-delta 0))
  "Return true when EVIDENCE satisfies the transfer gate (plan.md §29-30,
issues.md #41): at least MIN-REUSE independent reuses, zero severe
regressions, non-regressing held-out success (SUCCESS-DELTA >= MIN-SUCCESS-DELTA),
and non-increasing inference cost (TOKEN-DELTA <= MAX-TOKEN-DELTA) with at
least one strict improvement (positive success delta OR negative token delta)."
  (let ((reuses (transfer-evidence-reuse-count evidence))
        (s-delta (transfer-evidence-success-delta evidence))
        (t-delta (transfer-evidence-token-delta evidence))
        (regressions (transfer-evidence-severe-regressions evidence)))
    (and (>= reuses min-reuse)
         (zerop regressions)
         (>= s-delta min-success-delta)
         (<= t-delta max-token-delta)
         (or (> s-delta 0) (< t-delta 0)))))
