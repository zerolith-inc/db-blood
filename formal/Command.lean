-- One database, already typed inputs. The caller resolves names and stores the
-- resulting request. Blood checks argv syntax, wire JSON and integer bounds.
namespace Command

inductive Resource where
  | branch | snapshot
  deriving DecidableEq

inductive Action where
  | fork (name : String) (versionOrTime : Option (Sum Nat Nat)) (ttl : Option Nat)
  | restore (name : String) (ttl : Option Nat)
  | pin (name : String) (versionOrTime : Option (Sum Nat Nat))
  | drop | release | lifetime (ttl : Option Nat)

def lookup : Action → Resource
  | .restore .. | .release => .snapshot
  | _ => .branch

inductive Route where
  | post (destination : Resource)
  | delete (target : Resource) (id : Nat)
  | patch (id : Nat)

inductive Body where
  | create (name : String) (source : Resource) (id : Nat)
           (cut : Option (Sum Nat Nat)) (ttl : Option Nat)
  | change (ttl : Option Nat)
  | empty

def encode (id : Nat) : Action → Route × Body
  | .fork n c t => (.post .branch, .create n .branch id c t)
  | .restore n t => (.post .branch, .create n .snapshot id none t)
  | .pin n c => (.post .snapshot, .create n .branch id c none)
  | .drop => (.delete .branch id, .empty)
  | .release => (.delete .snapshot id, .empty)
  | .lifetime t => (.patch id, .change t)

def decode : Route × Body → Option (Resource × Nat × Action)
  | (.post .branch, .create n .branch id c t) => some (.branch, id, .fork n c t)
  | (.post .branch, .create n .snapshot id none t) => some (.snapshot, id, .restore n t)
  | (.post .snapshot, .create n .branch id c none) => some (.branch, id, .pin n c)
  | (.delete .branch id, .empty) => some (.branch, id, .drop)
  | (.delete .snapshot id, .empty) => some (.snapshot, id, .release)
  | (.patch id, .change t) => some (.branch, id, .lifetime t)
  | _ => none

theorem roundTrip (id : Nat) (a : Action) :
    decode (encode id a) = some (lookup a, id, a) := by
  cases a <;> rfl

def bind (id : Nat) (r : String) (explicitId : Option Nat) (explicitRequest : Option String)
    (a : Action) : Option (String × Route × Body) :=
  if explicitId.getD id = id ∧ explicitRequest.getD r = r then some (r, encode id a)
  else none

theorem submitted (id : Nat) (r : String) (i : Option Nat) (q : Option String)
    (a : Action) (req : String) (wire : Route × Body) :
    bind id r i q a = some (req, wire) →
    i.getD id = id ∧ q.getD r = r ∧ req = r ∧ decode wire = some (lookup a, id, a) := by
  unfold bind
  split
  · next h => intro h' ; cases h' ; exact ⟨h.1, h.2, rfl, roundTrip id a⟩
  · simp

end Command
