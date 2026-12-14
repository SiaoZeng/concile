import Std

/- Proposed decision at an Autopilot boundary, for ONE candidate wake and its goal.
   All inputs are supplied by the caller. This is a specification, not a binding
   to the Python ledger. No network, timers, provider calls or persistence. -/
namespace WorkGate

inductive Action where
  | stop | resolve | dispatch | wait | finish
  deriving Repr, DecidableEq

structure Snapshot where
  stopped : Bool
  hardBlock : Bool
  fresh : Bool
  allowed : Bool
  ready : Bool
  request : Bool
  job : Bool
  approval : Bool
  inflight : Bool
  quorum : Bool
  deriving Repr

def choose (s : Snapshot) : Action :=
  if s.stopped then .stop
  else if s.hardBlock then .resolve
  else if s.fresh then
    if !s.allowed then .resolve
    else if s.ready then .dispatch
    else .wait
  else if s.request || s.job || s.approval || s.inflight then .wait
  else if s.quorum then .finish
  else .resolve

theorem stopWins (s : Snapshot) (h : s.stopped) : choose s = .stop := by
  simp [choose, h]

theorem dispatchIff (s : Snapshot) :
    choose s = .dispatch ↔ s.stopped = false ∧ s.hardBlock = false ∧
      s.fresh = true ∧ s.allowed = true ∧ s.ready = true := by
  unfold choose
  repeat' split
  all_goals simp_all

theorem finishIff (s : Snapshot) :
    choose s = .finish ↔ s.stopped = false ∧ s.hardBlock = false ∧
      s.fresh = false ∧ s.request = false ∧ s.job = false ∧
      s.approval = false ∧ s.inflight = false ∧ s.quorum = true := by
  unfold choose
  repeat' split
  all_goals simp_all <;> grind

theorem waitingJob (s : Snapshot) (a : s.stopped = false)
    (b : s.hardBlock = false) (c : s.fresh = false) (d : s.job = true) :
    choose s = .wait := by
  simp [choose, a, b, c, d]

-- A successful claim consumes this exact wake key. Only external evidence can
-- produce another fresh key. A generic Continue has no such effect.
def claim (s : Snapshot) : Snapshot :=
  if choose s = .dispatch then { s with fresh := false } else s

theorem noReplay (s : Snapshot) : choose (claim s) ≠ .dispatch := by
  unfold claim
  split
  · simp [dispatchIff]
  · assumption

theorem claimIdempotent (s : Snapshot) : claim (claim s) = claim s := by
  exact ite_eq_right (noReplay s)

-- Two non-vacuity checks and a witness against counting only jobs and decisions.
def idle : Snapshot := ⟨false, false, false, true, true, false, false, false, false, true⟩
example : choose idle = .finish := by decide
example : choose { idle with fresh := true, job := true } = .dispatch := by decide
def legacyCompletionGuard (s : Snapshot) : Bool := s.quorum && !(s.job || s.approval)
example : let s := { idle with request := true }
          legacyCompletionGuard s = true ∧ choose s = .wait := by decide

-- Bit order, low bit first, is the field order of Snapshot.
def decode (n : Nat) : Snapshot :=
  ⟨n.testBit 0, n.testBit 1, n.testBit 2, n.testBit 3, n.testBit 4,
   n.testBit 5, n.testBit 6, n.testBit 7, n.testBit 8, n.testBit 9⟩

def symbol : Action → Char
  | .stop => 'S'
  | .resolve => 'R'
  | .dispatch => 'D'
  | .wait => 'W'
  | .finish => 'F'

end WorkGate

def main : IO Unit :=
  IO.println (String.ofList ((List.range 1024).map fun n =>
    WorkGate.symbol (WorkGate.choose (WorkGate.decode n))))
