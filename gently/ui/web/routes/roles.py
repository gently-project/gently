"""Embryo Role Registry route.

Returns the static REGISTRY of embryo roles from ``gently.harness.roles``, and
the standing questions a role (or an embryo) can carry.
Never raises a 500 — the registries are global and read-only.
"""

from fastapi import APIRouter

from gently.harness import questions
from gently.harness.roles import REGISTRY


def create_router(server) -> APIRouter:  # noqa: ARG001 (server not needed; registry is global)
    router = APIRouter()

    @router.get("/api/roles")
    async def get_roles():
        roles = [
            {
                "name": role.name,
                "description": role.description,
                "role_class": role.role_class,
                "ui_color": role.ui_color,
                "ui_icon": role.ui_icon,
                "default_cadence_seconds": role.default_cadence_seconds,
                # The standing questions an embryo of this role starts with.
                "questions": list(role.questions),
            }
            for role in REGISTRY.values()
        ]
        return {"roles": roles}

    @router.get("/api/questions")
    async def get_questions():
        """What perception can be asked on every volume: its tasks
        (`gently_perception.tasks.available()`), under the names and wording
        they go by here. A custom question, in the operator's or the agent's
        own words, is not listed: it lives on its embryo."""
        keys = ("name", "label", "description", "choices", "source", "cost")
        return {
            "questions": [{k: q.public()[k] for k in keys} for q in questions.REGISTRY.values()]
        }

    return router
