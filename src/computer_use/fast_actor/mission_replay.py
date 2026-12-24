"""Replay sampling on the original clock across both the rolling buffer and earlier checkpoints."""


def playback(samples, count):
    """Include the first and last frames, preserve the source clock."""
    if len(samples) <= count:
        return samples
    return [samples[round(i*(len(samples)-1)/(count-1))] for i in range(count)]


def replay_samples(episode, samples, checkpoints, limit, facts):
    if episode is not None and episode.frames:
        samples = [(s.frame,s.ms,s.jpeg) for s in episode.frames if not s.obscured]
        facts['excluded_obscured'] = len(episode.frames) - len(samples)
        facts['inputs_ms_key_down_dx_dy_transferred_origin'] = [
            (i.ms,i.key,i.down,i.dx,i.dy,i.transferred,i.origin) for i in list(episode.edges)[-120:]]
        first = episode.frames[0].ms
        prefix = [sample for sample in checkpoints if sample[1] < first]
        if prefix:
            # A dense final segment must not displace earlier milestones.
            early = max(1, limit // 2)
            def subset(items, limit):
                return items[-1:] if limit == 1 else playback(items, limit)
            head = subset(prefix, early) if early > 1 else prefix[:1]
            samples = head + subset(samples, limit - len(head))
    return samples
