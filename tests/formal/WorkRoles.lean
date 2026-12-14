import Std

/- Action visibility for a single ledger snapshot. The transaction also checks identity,
   room, revision and evidence. The Python tests exercise those checks against SQLite. -/
namespace WorkRoles

inductive Kind where
  | request | job | decision
  deriving DecidableEq

inductive State where
  | draft | pending | forwarded | acknowledged | running | waiting | review | blocked
  | completed | failed | cancelled
  deriving DecidableEq

inductive Role where
  | human | assigned | other
  deriving DecidableEq

inductive Dependency where
  | ready | unresolved | broken
  deriving DecidableEq

def openState (k : Kind) (s : State) : Bool :=
  match s with
  | .draft | .forwarded | .acknowledged => k == .request
  | .running | .waiting | .review | .blocked => k != .decision
  | .pending => true
  | _ => false

def reserved (s : State) : Bool := s == .running || s == .waiting

-- Model by destination, independently of the Python graph indexed by origin.
def edge (k : Kind) (s t : State) (check : Bool) : Bool :=
  match t with
  | .failed | .cancelled => true
  | .pending => s == .draft || s == .blocked
  | .acknowledged => k == .request && (s == .pending || s == .forwarded)
  | .completed => s != .draft && s != .blocked && (k != .job || s == .review)
  | .running => k != .decision && s != .draft && (s != .running || (k == .job && !check))
  | .waiting => s == .running || (k == .job && (s == .pending || (s == .waiting && !check)))
  | .review => k != .decision && s != .draft && s != .blocked && s != .review
  | .blocked => k != .decision && s != .draft && s != .blocked
  | _ => false

def allowed (k : Kind) (s t : State) (r : Role) (d : Dependency) (free check : Bool) : Bool :=
  openState k s && (!reserved t || free) &&
    match r with
    | .other => false
    | .human =>
      (t == .failed || t == .cancelled || d == .ready ||
        (d == .unresolved && (t == .blocked || t == .pending))) && edge k s t check
    | .assigned =>
      d == .ready && k != .decision && s != .draft && t != .pending &&
      t != .failed && t != .cancelled && !(k == .job && t == .completed) &&
      (edge k s t check || (k == .job && s == .review && t == .review))

variable (k : Kind) (s t : State) (r : Role) (d : Dependency) (free check : Bool)

theorem noForeignActions : allowed k s t .other d free check = false := by
  simp [allowed]

theorem noAgentDecisions : allowed .decision s t .assigned d free check = false := by
  simp [allowed]

theorem noAgentAcceptance : allowed .job s .completed .assigned d free check = false := by
  simp [allowed]

theorem agentNeedsReady (h : d ≠ .ready) : allowed k s t .assigned d free check = false := by
  simp [allowed, h]

theorem resourceExclusion (h : reserved t = true) : allowed k s t r d false check = false := by
  simp [allowed, h]

theorem reviewEvidenceIff :
    allowed .job .review .review r d free check = true ↔ r = .assigned ∧ d = .ready := by
  cases r <;> cases d <;> decide +revert

theorem reviewAcceptanceIff :
    allowed .job .review .completed r d free check = true ↔ r = .human ∧ d = .ready := by
  cases r <;> cases d <;> decide +revert

example : allowed .request .forwarded .completed .assigned .ready false false := by decide
example : allowed .job .review .review .assigned .ready false false := by decide
example : allowed .job .review .completed .human .ready false false := by decide

def states : List State :=
  [.draft, .pending, .forwarded, .acknowledged, .running, .waiting, .review, .blocked,
   .completed, .failed, .cancelled]

-- One row per kind and source. Each word lists destination bits in the order above.
def vectors : IO Unit := do
  for kind in [Kind.request, .job, .decision] do
    for src in states do
      let mut words := #[]
      for role in [Role.human, .assigned, .other] do
        for dep in [Dependency.ready, .unresolved, .broken] do
          for available in [false, true] do
            for pending in [false, true] do
              words := words.push (String.ofList (states.map fun dst =>
                if allowed kind src dst role dep available pending then '1' else '0'))
      IO.println (String.intercalate " " words.toList)

end WorkRoles

def main : IO Unit := WorkRoles.vectors
