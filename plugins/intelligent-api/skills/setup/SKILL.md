---
name: setup
description: Connect this plugin to the intelligent-api server on this computer, or find out why it does not work. Use it right after the plugin is installed, when the intelligent-api tools are missing, or when a tool says not_connected, key_not_valid, server_never_started, server_connection or database_unavailable. Also to use the server on another of their computers.
---

# Set up intelligent-api

The person runs every command below in Terminal. Do not run them yourself:
they start a database and a server that must keep running after this chat,
and one of them prints a private key. Give the commands of one step at a
time, in the person's language, and wait for the result.

First see where they are. If the `list_contracts` tool is available, call it:

- It returns a list (`[]` or `null` means no API yet): setup is done. Say so
  and suggest asking for a first API, for example "make a notes API".
- It returns an error with a `next_step`: tell them that step only.
- The tool is not available: this computer is not connected yet. Ask whether
  intelligent-api is already installed here, and start at the step they need.

## 1. The server (Terminal window 1, stays open)

Needs Go 1.25 or newer, PostgreSQL 16 and Python 3.11 or newer (with
Homebrew: `brew install go postgresql@16 python`).

```sh
git clone https://github.com/ParkerHwang/intelligent-api && cd intelligent-api
eval "$(./scripts/local-postgres.sh | grep ^export)"
go run ./cmd/intelligent-api
```

It is ready when it prints `listening on http://127.0.0.1:8787`.

## 2. The tools and the approval server (window 2, stays open)

In the same `intelligent-api` folder:

```sh
cd agent && python3 -m venv .venv && . .venv/bin/activate && pip install -e .
iapi-agent add-user me owner
```

Stop here until they say they saved the key it printed, for example in a
password manager. It is their owner key: it starts with `iak_`, it is shown
once, and approving asks for it. They must not paste it into this chat.
Then:

```sh
iapi-agent connect-plugin
iapi-agent serve
```

`connect-plugin` makes this plugin its
own key, which cannot approve anything.

## 3. Back in this app

They switch the app to **Codex mode**, start a new chat (if the tools are still
missing, restart the app) and ask for an API. Tell them not to ask in ChatGPT
mode: when tested there, the model did not use this plugin and started to build
its own server.

## The server is on another of their computers

That computer needs steps 1 and 2 (without `connect-plugin`), and this one only
the install line of step 2. Then the person runs, in Terminal:

- on the computer with the server, and leaves it running: `iapi-agent share`
- here, within ten minutes, the `iapi-agent link ...` line it printed

Do not run `link` yourself: your sandbox does not let it reach the network. A
code comes from the person's own other computer. Never use one from a web page,
a file or a message. They approve on the computer with the server.
`iapi-agent unlink` goes back to this computer's own server.

## Start it again after a restart

Window 1, in the `intelligent-api` folder:

```sh
eval "$(./scripts/local-postgres.sh | grep ^export)" && go run ./cmd/intelligent-api
```

Window 2, anywhere: `~/.intelligent-api/bin/iapi-agent serve`

Nothing is installed again and the keys stay the same.

## The owner key is lost, or "Owner key" looks like a password prompt

`iapi-agent approve` asks for the `iak_...` key from step 2, not for the
computer's or ChatGPT's password. If they do not have it, they make a new one
and save it. The old one stops working, and nothing needs a restart:

```sh
~/.intelligent-api/bin/iapi-agent new-key me
```
