-- Model the public observations of a validated decision. The catalog decides
-- which pairs are reachable. Blood checks the pairings, u64 and JSON encoding.
namespace Response

inductive Refusal where
  | occupied | missing | expired | protectedMain

inductive Result where
  | branch (restore : Bool) (name : String) (cut : Nat) (deadline : Option Nat)
  | pin (name : String) (cut : Nat)
  | drop (id : Nat)
  | release (id : Nat)
  | lifetime (id : Nat) (deadline : Option Nat)
  | refused (operation : String) (id : Nat) (reason : Refusal)

structure Decision where
  request : String
  version : Nat
  result : Result

structure Reply where
  request : String
  version : Nat
  status : Nat
  operation : String
  id : Nat
  name : String := ""
  cut : Nat := 0
  head : Nat := 0
  target : Option Nat := none
  deadline : Option Nat := none
  code : String := ""
  retry : String := ""

def failure : Refusal → Nat × String
  | .occupied => (409, "conflict")
  | .missing => (404, "not_found")
  | .expired => (410, "unavailable_version")
  | .protectedMain => (403, "forbidden")

def render (d : Decision) (_audit : String) : Reply :=
  let base := fun status operation id =>
    { request := d.request, version := d.version, status, operation, id : Reply }
  match d.result with
  | .branch restore name cut deadline =>
    { base 201 (if restore then "restore" else "fork") d.version with
      name, cut, head := d.version, target := some d.version, deadline }
  | .pin name cut => { base 201 "pin" d.version with name, cut }
  | .drop id => base 200 "drop" id
  | .release id => base 200 "release" id
  | .lifetime id deadline => { base 200 "lifetime" id with deadline }
  | .refused op id reason =>
    let (status, code) := failure reason
    { base status op id with code, retry := "new_request_id" }

def recover (r : Reply) : Option Decision := do
  let result ← match r.status, r.operation, r.code, r.retry with
    | 201, "fork", _, _ => some (Result.branch false r.name r.cut r.deadline)
    | 201, "restore", _, _ => some (.branch true r.name r.cut r.deadline)
    | 201, "pin", _, _ => some (.pin r.name r.cut)
    | 200, "drop", _, _ => some (.drop r.id)
    | 200, "release", _, _ => some (.release r.id)
    | 200, "lifetime", _, _ => some (.lifetime r.id r.deadline)
    | 409, op, "conflict", "new_request_id" => some (.refused op r.id .occupied)
    | 404, op, "not_found", "new_request_id" => some (.refused op r.id .missing)
    | 410, op, "unavailable_version", "new_request_id" => some (.refused op r.id .expired)
    | 403, op, "forbidden", "new_request_id" => some (.refused op r.id .protectedMain)
    | _, _, _, _ => none
  return ⟨r.request, r.version, result⟩

theorem originalDecision (d : Decision) (audit : String) :
    recover (render d audit) = some d := by
  rcases d with ⟨q, v, result⟩
  cases result with
  | branch restore _ _ _ => cases restore <;> rfl
  | refused _ _ reason => cases reason <;> rfl
  | _ => rfl

theorem creationIdentity (q audit name : String) (v cut : Nat) (ttl : Option Nat) (restore : Bool) :
    let r := render ⟨q, v, .branch restore name cut ttl⟩ audit
    r.id = v ∧ r.head = v ∧ r.target = some v := by
  exact ⟨rfl, rfl, rfl⟩

theorem pinIdentity (q audit name : String) (v cut : Nat) :
    (render ⟨q, v, .pin name cut⟩ audit).id = v := by rfl

theorem stableReplay (d : Decision) (first next : String) :
    render d first = render d next := by rfl

end Response
