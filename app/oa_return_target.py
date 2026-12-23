"""Resolve the one-step DingTalk OA return target from live provider data."""

OA_START_ACTIVITY_ID = "sid-startevent"
OA_REVERT_FOR_APPROVAL = "REVERT_FOR_APPROVAL"
OA_REVERT_FOR_RESUBMIT = "REVERT_FOR_RESUBMIT"


def previous_return_route(
    routes: dict, native: dict, process_id: str, task_id: str
) -> tuple[str, str] | None:
    if routes.get("success") is not True or routes.get("dingOpenErrcode") != 0:
        return None
    route_result = routes.get("result")
    activities = route_result.get("instRevertActivities") if isinstance(route_result, dict) else None
    if not isinstance(activities, list):
        return None
    # DingTalk numbers approval destinations backwards from the current task.
    # Resubmission has no approvalIndex. Never substitute the next listed node.
    previous = [
        item for item in activities
        if isinstance(item, dict) and type(item.get("approvalIndex")) is int
        and item["approvalIndex"] == 0
    ]
    if len(previous) == 1:
        node = previous[0]
        activity_id = node.get("activityId")
        if not isinstance(activity_id, str) or not activity_id.strip() or activity_id == OA_START_ACTIVITY_ID:
            return None
        action = OA_REVERT_FOR_APPROVAL
    elif len(activities) == 1 and isinstance(activities[0], dict):
        node = activities[0]
        activity_id = node.get("activityId")
        if activity_id != OA_START_ACTIVITY_ID or node.get("approvalIndex") is not None:
            return None
        action = OA_REVERT_FOR_RESUBMIT
    else:
        return None
    if node.get("revertAction") != action:
        return None
    live_owner = _single_owner(node.get("activityActioners"))
    if not live_owner or live_owner != _single_owner(node.get("actualActioners")):
        return None

    detail = native.get("result")
    if (
        native.get("success") is not True or not isinstance(detail, dict)
        or detail.get("processInstanceId") != process_id
    ):
        return None
    if activity_id == OA_START_ACTIVITY_ID and detail.get("originatorUserid") != live_owner:
        return None
    tasks, records = detail.get("tasks"), detail.get("operationRecords")
    if not isinstance(tasks, list) or not isinstance(records, list):
        return None
    if not any(
        isinstance(task, dict) and str(task.get("taskId")) == task_id
        and task.get("taskStatus") == "RUNNING"
        and str(task.get("userId") or task.get("userid") or "") != live_owner
        for task in tasks
    ):
        return None
    # Use the provider's ordered operation history to corroborate the actual
    # member and activity in this visit, including after a return/resubmission.
    for record in reversed(records):
        kind = record.get("type") if isinstance(record, dict) else None
        if not isinstance(kind, str):
            continue
        if kind.startswith(("EXECUTE_TASK_", "REDIRECT_", "APPEND_TASK_")) or kind == "START_PROCESS_INSTANCE":
            if kind == "START_PROCESS_INSTANCE":
                if activity_id == OA_START_ACTIVITY_ID and record.get("userId") == live_owner:
                    return activity_id, action
                return None
            return (activity_id, action) if (
                kind == "EXECUTE_TASK_NORMAL" and record.get("result") == "AGREE"
                and record.get("activityId") == activity_id
                and str(record.get("userId") or "") == live_owner
            ) else None
    return None


def _single_owner(actioners: object) -> str | None:
    if not isinstance(actioners, list) or len(actioners) != 1:
        return None
    member = actioners[0]
    if not isinstance(member, dict) or "已离职" in str(member.get("name") or ""):
        return None
    return str(member.get("emplId") or "").strip() or None
