"""``/tameru pin TEXT``, ``/tameru unpin N``, ``/tameru pins``: instructions kept word for word through summaries.

Same shape as the other verbs: a ``--lifecycle`` guard (Desktop always sends it), one short refusal reason, and the
fresh snapshot back. They run only on the user's own clients (see ``activity.GATED_VERBS``).
"""
from __future__ import annotations

from .posture_commands import _split_lifecycle
from .session_policy import PolicyError

PIN_HELP = "Use /tameru pin TEXT, /tameru unpin NUMBER, /tameru pins, or /tameru pins migrate|discard [confirm]."


def _split_pin_lifecycle(parts, *, json_mode):
    if json_mode and len(parts) >= 2 and parts[-2] == "--lifecycle" and parts[-1]:
        return parts[-1], list(parts[:-2])
    return None, list(parts)


def pin_command(verb: str, engine, parts, *, session_id, lifecycle_id, json_mode):
    if verb == "pin":
        requested_life, args = _split_pin_lifecycle(parts, json_mode=json_mode)
    else:
        requested_life, args = _split_lifecycle(parts, help_text=PIN_HELP)
    if requested_life is not None and requested_life != lifecycle_id:
        raise PolicyError("The active session changed. Open context details again.")
    confirmed_migration = verb == "pins" and len(args) == 2 and args[1] == "confirm" and args[0] in ("migrate", "discard")
    if json_mode and requested_life is None and (verb != "pins" or confirmed_migration):
        raise PolicyError("Refresh context details before changing anything.")
    if verb == "pins":
        if not args:
            held = len(engine._pins.held)
            message = f"{len(engine._pins.items)} pinned." if engine._pins.items else "Nothing is pinned."
            if held:
                message += (f" {held} saved pin{'s' if held != 1 else ''} hold invisible characters and stay inactive. "
                            "Run /tameru pins migrate to review migration, or /tameru pins discard to remove them.")
            outcome = {"message": message}
        elif args == ["migrate"] or args == ["discard"]:
            action = args[0]
            held = len(engine._pins.held)
            if not held:
                raise PolicyError("No saved pins are waiting for a migration decision.")
            if action == "migrate":
                with engine._activity.lifecycle_lock:
                    plan = engine._pins.migration_plan()
                    engine._pins_migration_preview = (action, session_id, tuple(engine._pins.durable_items()))
                proposed = "".join(f"\n  {index}. {text}" for index, text in enumerate(plan["migrated_items"], 1))
                outcome = {"message": (f"Migration would rewrite the saved pin record: {plan['migrated']} held pin{'s' if plan['migrated'] != 1 else ''} "
                                       f"would become visible again and {plan['dropped']} would be dropped because the visible text still cannot be pinned."
                                       + proposed + "\nRun /tameru pins migrate confirm to do it."),
                           "migration": plan}
            else:
                with engine._activity.lifecycle_lock:
                    engine._pins_migration_preview = (action, session_id, tuple(engine._pins.durable_items()))
                outcome = {"message": (f"Discarding would rewrite the saved pin record and remove {held} inactive pin{'s' if held != 1 else ''} "
                                       "that hold invisible characters. Run /tameru pins discard confirm to do it."),
                           "migration": {"held": held}}
        elif confirmed_migration:
            from .session_pins import write_record

            action = args[0]
            with engine._activity.lifecycle_lock:
                preview = getattr(engine, "_pins_migration_preview", None)
                if preview != (action, session_id, tuple(engine._pins.durable_items())):
                    raise PolicyError(f"The saved pins changed since the preview. Run /tameru pins {action} again before confirming.")
                staged = engine._pins.copy()
                if action == "migrate":
                    plan = staged.migrate_held()
                    message = (f"Saved pins migrated: {plan['migrated']} visible again, {plan['dropped']} dropped. "
                               "The inactive originals were rewritten.")
                    migration = plan
                else:
                    count = staged.discard_held()
                    message = f"Discarded {count} inactive pin{'s' if count != 1 else ''} holding invisible characters."
                    migration = {"held": count, "migrated": 0, "dropped": count}
                if write_record(engine, staged.durable_items()):
                    engine._pins.adopt(staged)
                    if hasattr(engine, "_pins_migration_preview"):
                        del engine._pins_migration_preview
                    outcome = {"message": message, "migration": migration}
                else:
                    outcome = {"message": ("The durable store did not confirm the rewrite, so no pins were migrated or discarded; "
                                          "the pins were left unchanged. Try the confirmation again.")}
        else:
            raise PolicyError(PIN_HELP)
    elif verb == "pin":
        if not args:
            raise PolicyError(PIN_HELP)
        outcome = engine.pin_change("pin", " ".join(args))
    else:
        if len(args) != 1 or not args[0].isdigit():
            raise PolicyError(PIN_HELP)
        outcome = engine.pin_change("unpin", int(args[0]))
    return {"ok": True, "kind": "pins", "verb": verb, "pin": {"verb": verb, "items": list(engine._pins.items), **outcome},
            **engine.activity_snapshot()}
