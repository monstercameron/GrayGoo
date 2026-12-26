;;;; src/promotion/policy.lisp — Versioned, rollback-capable agent policy engine.
;;;;
;;;; Plan reference: plan.md §39-40 (meta-improvement loop). Supports
;;;; one-variable-at-a-time policy proposals, monotonic generation promotion,
;;;; and instant rollback to any prior policy generation.

(in-package :evo.policy)

(defvar *policy-lock* (sb-thread:make-mutex :name "evo.policy")
  "Serializes policy proposals, promotions, and rollbacks.")

(defvar *policy-generation* 0
  "Current agent-policy generation (monotonically incremented on change).")

(defvar *policy-state* (make-hash-table :test 'eq :synchronized t)
  "Active policy variable -> value map.")

(defvar *policy-history* (make-hash-table :test 'eql :synchronized t)
  "Generation -> alist snapshot of policy variables for instant rollback.")

(defvar *pending-proposals* nil
  "List of proposed policy change plists awaiting promotion.")

(defun %alist-of (table)
  (let (out)
    (maphash (lambda (k v) (push (cons k v) out)) table)
    (sort out #'string< :key (lambda (pair) (symbol-name (car pair))))))

(unless (gethash 0 *policy-history*)
  (setf (gethash 0 *policy-history*) nil))

(defun policy-generation ()
  "Return the current agent-policy generation."
  *policy-generation*)

(defun current-policy-generation ()
  "Alias for POLICY-GENERATION."
  (policy-generation))

(defun policy-value (variable &optional default)
  "Return the currently active value of policy VARIABLE, or DEFAULT."
  (check-type variable symbol)
  (multiple-value-bind (val present-p) (gethash variable *policy-state*)
    (if present-p val default)))

(defun policy-snapshot (&optional (generation *policy-generation*))
  "Return an alist snapshot of policy bindings at GENERATION."
  (multiple-value-bind (snap present-p) (gethash generation *policy-history*)
    (unless present-p
      (error "Unknown policy generation ~S." generation))
    (copy-tree snap)))

(defun propose-policy-change (variable value &key (reason ""))
  "Record a one-variable policy proposal for offline/canary validation.
Does not mutate active policy until PROMOTE-POLICY-CHANGE is called."
  (check-type variable symbol)
  (sb-thread:with-mutex (*policy-lock*)
    (let ((proposal (list :variable variable
                          :previous (gethash variable *policy-state*)
                          :value value
                          :base-generation *policy-generation*
                          :reason reason)))
      (push proposal *pending-proposals*)
      proposal)))

(defun promote-policy-change (proposal)
  "Commit a validated policy PROPOSAL under a new monotonic generation."
  (let ((variable (getf proposal :variable))
        (value (getf proposal :value))
        (base (getf proposal :base-generation)))
    (check-type variable symbol)
    (sb-thread:with-mutex (*policy-lock*)
      (when (and (integerp base) (/= base *policy-generation*))
        (error "Stale policy proposal: base ~S /= current ~S."
               base *policy-generation*))
      (setf (gethash variable *policy-state*) value)
      (let ((new-gen (1+ *policy-generation*)))
        (setf (gethash new-gen *policy-history*) (%alist-of *policy-state*))
        (setf *policy-generation* new-gen)
        (setf *pending-proposals* (remove proposal *pending-proposals* :test #'eq))
        new-gen))))

(defun rollback-policy (target-generation)
  "Restore policy bindings from TARGET-GENERATION under a fresh monotonic generation."
  (sb-thread:with-mutex (*policy-lock*)
    (multiple-value-bind (snap present-p) (gethash target-generation *policy-history*)
      (unless present-p
        (error "Cannot roll back to unknown policy generation ~S." target-generation))
      (clrhash *policy-state*)
      (dolist (pair snap)
        (setf (gethash (car pair) *policy-state*) (cdr pair)))
      (let ((new-gen (1+ *policy-generation*)))
        (setf (gethash new-gen *policy-history*) (copy-tree snap))
        (setf *policy-generation* new-gen)
        new-gen))))
