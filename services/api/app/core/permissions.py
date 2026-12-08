"""Role-based permissions. Modules register their own permissions here at import
time, so adding a module never requires editing a central list."""
from __future__ import annotations

ROLES = ("owner", "admin", "manager", "agent", "viewer")
RANK = {r: i for i, r in enumerate(reversed(ROLES))}  # viewer=0 ... owner=4

# permission -> minimum role
_PERMISSIONS: dict[str, str] = {
    "workspace.read": "viewer",
    "workspace.update": "admin",
    "workspace.manage_members": "admin",
    "workspace.create_client": "admin",
    "workspace.view_audit": "manager",
    "workspace.view_usage": "manager",
}


def register(permission: str, min_role: str) -> None:
    if min_role not in ROLES:
        raise ValueError(min_role)
    _PERMISSIONS[permission] = min_role


def allowed(role: str, permission: str) -> bool:
    need = _PERMISSIONS.get(permission)
    if need is None:
        return False  # unknown permission: deny
    return RANK[role] >= RANK[need]


def can_assign(actor_role: str, target_role: str) -> bool:
    """Admins can assign roles below admin; only owners can create admins/owners."""
    if actor_role == "owner":
        return True
    return RANK[actor_role] > RANK[target_role]
