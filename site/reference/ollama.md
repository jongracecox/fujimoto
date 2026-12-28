# Ollama models

fujimoto can run every session through Ollama, so a local or
cloud model backs Claude Code:

```sh
fujimoto config set ollama_enabled true --global
# optionally pin the model (otherwise the first one `ollama ls` lists is used)
fujimoto config set ollama_model glm-5.3-flash:cloud --global
```

With that set, each new or resumed session launches as

```sh
ollama launch claude --model glm-5.3-flash:cloud -- <claude arguments>
```

so the session is still wholly Claude Code — worktrees, prompts, broadcast
hooks and everything else pass through unchanged. The model rides the
launcher rather than a claude `--model` flag, and the usual model chain still
works for it: a project `.fujimoto.yaml` `model` wins, then `ollama_model`,
then the first model `ollama ls` lists. A session's own launch options may
still carry a claude-side `--model`, which then applies to claude itself.
The default is never saved into a session's options, just like the plain
`model` key. Detection is advisory: fujimoto checks whether `ollama` is on
PATH and answers, but never turns it on by itself, and a missing ollama
surfaces as a launch error in the session, not a fujimoto crash.
