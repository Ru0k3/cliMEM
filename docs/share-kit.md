# Share kit (drafts only, nothing posted)

Draft copy for sharing cliMEM. Nothing in this file has been posted.
Review every claim before use. If the code changes, fix the copy first.

Claims rule for every draft below: cliMEM works with OpenCode through an
OpenAI-compatible Chat Completions endpoint today. Do not claim Claude
Code or Codex support until those endpoints exist and are tested. Do not
claim "fully local", "no extra cost", user counts, stars, or speed
numbers. None of those are proven here.

Links used in drafts:

- Repo: https://github.com/Ru0k3/cliMEM
- Demo: https://youtu.be/uCybQO2Kptk
- Instagram: https://www.instagram.com/alchemists.ai/

## Suggested GitHub repo description

Short version (fits the repo About box):

```text
Local memory proxy for CLI coding agents (Claude Code, Codex, OpenCode). Remembers project decisions in Cognee and injects them into the next session.
```

Even shorter, if space is tight:

```text
Persistent per-project memory for OpenCode, via a local Cognee-backed proxy.
```

## Suggested GitHub topics

```text
cli, coding-agent, claude-code, codex, opencode, memory, cognee, knowledge-graph,
vector-search, fastapi, python, llm, developer-tools, proxy
```

Pick the ones that fit GitHub's topic limit. Do not add `claude-code` or
`codex` topics until those agents actually work through cliMEM.

## LinkedIn post draft

```text
Your coding agent forgets your project every time you close it.

You explain the architecture on Monday. On Tuesday, you explain it again.
Same naming rules. Same open threads. Same decisions.

We built cliMEM to fix that one problem.

cliMEM is a small local proxy. It sits between OpenCode and your AI
provider. Before each request, it searches project memory and adds the
relevant facts back into the conversation. After the session, it pulls
decisions and open threads out of the chat and stores them in Cognee, a
graph + vector memory engine.

Next session starts with context, not a blank stare.

Honest limits, because they matter:
- OpenCode path works today. Claude Code and Codex need protocol work
  first, and we say so in the README.
- Memory building calls an LLM, so it adds some cost and latency.
- One project at a time. It is a local tool, not a hosted service.

Built by Team AIALCHEMISTS at the WeMakeDevs hackathon,
"The Hangover Part AI: Where's My Context?"

Code: https://github.com/Ru0k3/cliMEM
Demo: https://youtu.be/uCybQO2Kptk

What is the one thing your coding agent keeps forgetting?
```

## Instagram caption draft

```text
POV: your coding agent forgot the whole project. Again.

cliMEM remembers it for you.

It sits between OpenCode and your AI provider, stores your project
decisions in Cognee, and puts them back into the next session.

No more re-explaining the architecture every morning.

Built by Team AIALCHEMISTS at the WeMakeDevs hackathon.

Repo link in bio. Demo on YouTube: search cliMEM.

#buildinpublic #codingagent #opencode #llm #developertools
#hackathon #python #opensource
```

Note: only use "link in bio" if the bio link is actually set. Check
before posting. Also check the `opensource` hashtag: the repo has no
licence file yet, so either add a licence first or drop that hashtag.

## Reel script draft (30 to 45 seconds)

One take, screen recording plus voiceover. Show the real terminal. Do
not fake the recall result. If recall fails on camera, fix the setup and
record again, or show the failure and say what you learned.

| Time | Screen | Say |
|---|---|---|
| 0-3s | OpenCode, empty new session | "My coding agent forgot my whole project again." |
| 3-8s | Type: "What database did we decide to use, and why?" Agent has no answer, or guesses. | "I explained this yesterday. It remembers nothing." |
| 8-15s | Terminal 1: `climem start` from the project root. Show the banner. | "So we built cliMEM. A small local proxy with memory." |
| 15-25s | Terminal 2: `climem configure opencode`, open OpenCode, state a decision in plain words. | "It stores decisions from the chat in Cognee, a graph and vector memory engine." |
| 25-35s | Close OpenCode. Reopen it. Ask the same database question. Show the answer using the stored decision. | "Next session, the context is back. No re-explaining." |
| 35-45s | README support table on screen. | "OpenCode works today. Claude Code and Codex are next, and the README says so plainly. Link in bio." |

On-screen text, kept short:

```text
Your agent forgets. cliMEM remembers.
Local proxy + Cognee memory
github.com/Ru0k3/cliMEM
```

## Carousel draft (6 slides)

Slide size and style are a design choice. Keep one idea per slide, big
text, no tiny screenshots of code.

1. **Your coding agent has no memory.**
   Close the terminal. The decisions are gone.
2. **So you re-explain everything.**
   Architecture. Naming rules. The bug you were halfway through.
3. **cliMEM sits in the middle.**
   OpenCode -> cliMEM on your machine -> your AI provider.
4. **It remembers what matters.**
   Decisions, conventions, and open threads go into Cognee graph +
   vector memory, scoped to your project folder.
5. **Next session starts with context.**
   Relevant facts are added back before each request, with a live file
   tree.
6. **Honest status.**
   OpenCode works today. Claude Code and Codex need protocol work.
   Memory calls add some cost. Code and demo links in bio.

## Short post draft (X / Threads style)

```text
Your coding agent forgets your project every time you close it.

cliMEM is a local proxy that remembers project decisions in Cognee and
injects them into your next OpenCode session.

OpenCode today. Claude Code and Codex honestly marked as not yet.

https://github.com/Ru0k3/cliMEM
```

## Checklist before posting any of this

- [ ] README support table still matches the code.
- [ ] Demo link opens and shows the current flow.
- [ ] Bio link is set, if the copy says "link in bio".
- [ ] No claim of Claude Code or Codex support.
- [ ] No "fully local", "free", or "no extra cost" claim.
- [ ] No user, star, or speed numbers that are not proven.
- [ ] Licence question settled before using "open source" wording.
- [ ] Team name and hackathon name spelled as the team wants.
