import Std

/- A path tracks the seats that have seen an addressed outcome, including its author,
   and whether a verified ledger change already travelled back. Each call concerns
   an explicit done-to marker and one enabled, unparked target. This is eligibility,
   not permission to bypass human stops, the round cap, or the stagnation check. -/
namespace DoneRelay

-- none = suppressed; some b = one eligible notification carrying the new return bit.
def follow (same seen changed returned : Bool) : Option Bool :=
  if same then none
  else if seen then
    if changed && !returned then some true else none
  else some returned

theorem newRecipient (changed returned : Bool) :
    follow false false changed returned = some returned := by
  simp [follow]

theorem noSelf (seen changed returned : Bool) :
    follow true seen changed returned = none := by
  simp [follow]

theorem noEcho (returned : Bool) : follow false true false returned = none := by
  simp [follow]

theorem returnIff (changed returned : Bool) :
    (follow false true changed returned).isSome ↔ changed = true ∧ returned = false := by
  cases changed <;> cases returned <;> decide

theorem noSecondReturn (changed : Bool) : follow false true changed true = none := by
  cases changed <;> decide

-- For a fixed finite roster a pure notification chain strictly decreases this measure:
-- one token per previously unseen target plus at most one evidenced return. Distinct
-- new assignments, handoffs, and the beginning of a new user turn start their own paths.
def remaining (unseen : Nat) (returned : Bool) : Nat := unseen + if returned then 0 else 1

theorem progress (same seen changed returned next : Bool) (unseen : Nat)
    (eligible : follow same seen changed returned = some next) (room : seen = false → 0 < unseen) :
    remaining (if seen then unseen else unseen - 1) next < remaining unseen returned := by
  cases same <;> cases seen <;> cases changed <;> cases returned <;> cases next <;>
    simp_all [follow, remaining] <;> omega

-- A first notification is deferred when its target is busy. A same-batch/earlier
-- completion cannot consume it. An exact receipt can.
def wake (busy received : Bool) : Bool :=
  let eligible := (follow false false false false).isSome
  let pending := eligible && busy
  let ready := eligible && !busy
  ready || (pending && !received)

theorem completionOrder (aBusy bBusy : Bool) :
    (wake aBusy false, wake bBusy false) = (true, true) := by
  cases aBusy <;> cases bBusy <;> decide

example : wake true true = false := by decide
example : follow false true true false = some true := by decide

def symbol : Option Bool → Char
  | none => '-'
  | some false => '0'
  | some true => '1'

end DoneRelay

def main : IO Unit :=
  IO.println (String.ofList ((List.range 16).map fun n =>
    DoneRelay.symbol (DoneRelay.follow (n.testBit 3) (n.testBit 2) (n.testBit 1) (n.testBit 0))))
