# Replay a conversation decision

[English overview](../README.md) · [中文说明](../README.zh-CN.md) · [Python source](decisions.py)

Run `uv run --locked python examples/decisions.py` from the repository root. After dependency setup the script runs offline. It uses a fixed UTC clock and prints the results of two independent policy calls. No messages are sent.

![Lin’s two messages form one proposed turn. The audience and time determine whether her private plan can be recalled.](../docs/assets/decisions.svg)

## Expected output

```text
Target: m2 (directed)
One turn: m2, m3
Superseded: m1, m4

Day  0  Lin  dm-lin  retention=1.00000  ALLOW
Day  0  Lin  group   retention=1.00000  BLOCK
Day  0  Bo   dm-bo   retention=1.00000  BLOCK
Day 15  Lin  dm-lin  retention=0.03125  BLOCK
```

## What the inputs mean

The group chat on the left illustrates the metadata passed to [`plan_turn`](../src/nexus/modules/conversation/domain/turn_plan.py). It receives message IDs, senders, ages and a directed flag. It never reads the illustrated dialogue. The mention is 12 seconds old and the follow-up is 9 seconds old. Bo’s newer message does not displace the mention. Superseded messages stay in the conversation history.

The private episode on the right comes from a separate direct chat. Lin told the agent she was going to see a movie and asked it to keep the plan private. [`disclosure`](../src/nexus/modules/conversation/domain/episode.py) checks whether the episode is eligible for use. An `ALLOW` result leaves the decision to use it to later stages. A `BLOCK` result does not delete the source message.

## Try a boundary case

In [decisions.py](decisions.py), change the final case from `("Lin", "dm-lin", True, 15)` to `("Lin", "dm-lin", True, 12)` and run the same command again.

```text
Day 12  Lin  dm-lin  retention=0.06250  ALLOW
```

With one confirmation, this leisure episode has a three-day half-life. Four half-lives leave 1/16 of the original weight, above the 0.05 threshold. Five leave 1/32. Changing the age does not grant Bo access to Lin’s private episode.
