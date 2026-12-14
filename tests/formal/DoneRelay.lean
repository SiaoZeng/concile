import Std

/- A result can notify each new recipient once. A new assignment starts a new path.
   The round cap, permission checks and human stops can still prevent dispatch. -/
namespace DoneRelay

def follow (same seen : Bool) : Bool := !same && !seen

theorem newRecipient : follow false false = true := by decide

theorem noSelf (seen : Bool) : follow true seen = false := by simp [follow]

theorem noEcho (same : Bool) : follow same true = false := by simp [follow]

theorem progress (same seen : Bool) (unseen : Nat)
    (eligible : follow same seen = true) (room : seen = false → 0 < unseen) :
    unseen - 1 < unseen := by
  simp [follow] at eligible
  have := room eligible.2
  omega

def wake (busy received : Bool) : Bool :=
  let eligible := follow false false
  (eligible && !busy) || (eligible && busy && !received)

theorem completionOrder (aBusy bBusy : Bool) :
    (wake aBusy false, wake bBusy false) = (true, true) := by
  cases aBusy <;> cases bBusy <;> decide

example : wake true true = false := by decide

end DoneRelay

def main : IO Unit :=
  IO.println (String.ofList ((List.range 4).map fun n =>
    if DoneRelay.follow (n.testBit 1) (n.testBit 0) then '1' else '0'))
