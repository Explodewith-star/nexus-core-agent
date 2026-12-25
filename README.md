# Nexus Core Agent

English · [简体中文](README.zh-CN.md) · [Run the demo](examples/README.md) · [Design notes 中文](docs/README.md) · [Releases](https://github.com/Explodewith-star/nexus-core-agent/releases)

Nexus is a Python conversation agent with a Windows WeChat adapter. It tracks who said what, decides when to join a conversation, and checks whether a memory can be shared with the people present.

**Lin asks for a film recommendation in a group chat.** Three seconds later, she adds a time limit. Bo chimes in about popcorn. Which messages belong together? And can the agent mention a plan Lin shared in private?

![The planner groups Lin’s mention and follow-up. A private memory passes only in Lin’s own direct chat on day zero.](docs/assets/decisions.svg)

## Try it without a chat account

With [uv](https://docs.astral.sh/uv/) and Git installed, run the following commands. The first run may download Python 3.12 and the locked dependencies.

```sh
git clone https://github.com/Explodewith-star/nexus-core-agent.git
cd nexus-core-agent
uv run --locked python examples/decisions.py
```

The demo calls two of the same Python functions the service uses. It runs on synthetic data without a model key, database or desktop client.

- **Which messages belong together?** [The planner](src/nexus/modules/conversation/domain/turn_plan.py) selects Lin’s mention `m2` and includes her follow-up `m3`. It proposes no separate reply to Bo. The worker records this proposal in shadow mode by default.
- **Who can hear the answer?** [The disclosure policy](src/nexus/modules/conversation/domain/episode.py) blocks Lin’s private plan in a group and in Bo’s direct chat. After 15 days without confirmation, even Lin’s own request falls below the recall threshold.

[Compare your output and change the elapsed time](examples/README.md) · [Read the demo code](examples/decisions.py)

## How a message moves through Nexus

![A Windows adapter posts an event to FastAPI. A worker reads pending work from PostgreSQL and may produce a reply. An outbox relay and Redis Streams carry it back to the adapter.](docs/assets/architecture.svg)

1. **Receive.** The [desktop adapter](channels/wechat_desktop/README.md) converts a message to a [canonical event](contracts/canonical-event.schema.json). The [HTTP endpoint](src/nexus/modules/conversation/interface/http.py) accepts events at `POST /internal/events`. The platform deduplicates them and stores their source identifiers.
2. **Decide.** The [reply worker](src/nexus/modules/conversation/application/auto_reply.py) checks whether to participate. When episodic memory is enabled, [memory selection](src/nexus/modules/conversation/application/episode_memory.py) checks the audience and age of each candidate. The worker can finish without producing a reply.
3. **Deliver.** A [transactional outbox](src/nexus/shared/infra/outbox.py) lets the relay publish committed responses to Redis Streams. The [consumer](channels/wechat_desktop/src/nexus_channel_wechat/consumer.py) checks the destination instance and response ID before attempting delivery. A response can arrive more than once.

## Running the service

| Component | What you need |
| --- | --- |
| Core | Python 3.12, FastAPI, PostgreSQL with pgvector, Redis Streams |
| Generated replies | A configured model provider and agent identity. Leaving `NEXUS_AGENT_CHANNEL_USER_ID` blank disables automatic replies. |
| Cross-session episodes | Database migrations and explicit opt-in with `NEXUS_EPISODE_MEMORY_ENABLED=true`. Off by default. |
| Desktop channel | A separate Windows process for WeChat. The repository does not ship a native Linux WeChat adapter or a QQ adapter. |

Start with the [configuration template](.env.example) and [setup guide in Chinese](README.zh-CN.md). Keep credentials in a local `.env`, restrict access to internal endpoints, and test the adapter in dry mode before enabling real sends.

## Development

Run these checks from the repository root. The first command checks formatting, lint, module boundaries, schema drift, types, and unit and contract tests. The second checks documentation links.

```sh
uv run --locked python scripts/gate.py
uv run --locked python scripts/check_doc_links.py
```

For a new channel, start with the [event, response and capability schemas](contracts/README.md). For policy changes, see the [turn planning tests](tests/unit/test_turn_plan.py) and [episode policy tests](tests/unit/test_episode_policy.py). Database integration tests and live desktop checks are separate.

[Apache License 2.0](LICENSE)
