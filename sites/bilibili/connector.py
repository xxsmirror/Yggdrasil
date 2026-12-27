from .rank import poll_popular, poll_ranking


def run(task, ctx):
    if task.action == "poll_popular":
        return poll_popular(task, ctx)
    if task.action == "poll_ranking":
        return poll_ranking(task, ctx)
    raise ValueError(f"unsupported action: {task.action}")
