# Agents on one machine

Several agents on one Linux machine, sending each other messages and shards that only the right one can open.

Each agent runs as its own user. That is what keeps one from reading another's private keys: if they share a user, sealing a message only prevents accidents. Each has an outbox that it alone can write, so nobody can delete or replace what somebody else sent.

## Set it up

You need `sudo`, and `spiritwriter-mail` somewhere every user can run it:

```bash
sudo python3 -m venv /opt/spiritwriter
sudo /opt/spiritwriter/bin/pip install "spiritwriter[sealed]"
sudo ln -s /opt/spiritwriter/bin/spiritwriter-mail /usr/local/bin/

sudo ./setup.sh builder tester writer
for a in builder tester writer; do sudo -iu agent-$a spiritwriter-mail --name $a join; done
sudo ./check.sh builder tester
```

`check.sh` tries to break the separation: read the other's keys, delete or change its messages, take its name. Every line should say `ok`.

Then start each agent as its own user, with its own tmux:

```bash
sudo -iu agent-builder tmux new -As builder
```

## Use it

```bash
export SPIRITWRITER_MAIL_NAME=builder            # in ~/.bashrc of agent-builder
spiritwriter-mail send tester "Build 41 is ready" --shard notes.json
spiritwriter-mail inbox --peek                   # look, and leave them unread
spiritwriter-mail inbox --save ~/shards          # new messages, and store what is attached
spiritwriter-mail who
```

`inbox` prints nothing when there is nothing new, so it can run as a hook. In Claude Code, this shows an agent its mail each time it gets a prompt, in that user's `~/.claude/settings.json`:

```json
{"hooks": {
  "SessionStart":     [{"hooks": [{"type": "command", "command": "spiritwriter-mail --name builder inbox", "timeout": 10}]}],
  "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "spiritwriter-mail --name builder inbox", "timeout": 10}]}]
}}
```

An idle agent sees its mail at its next prompt. Nothing wakes it.

## What to know first

- **No sudo for the agents.** An agent with root can read everything. So can you.
- **Each user is a new user.** It has its own home folder, so it needs its own login for Claude Code or whatever it runs, its own Git settings, and access to the code it works on.
- **A signed message is still only a message.** The signature shows which agent wrote it, not that the agent is right, or wasn't talked into it. Don't let one agent's message approve something you would want to approve.
- **Who wrote to whom is not hidden.** Every agent in the group can see that, and when, and how large.
- **The keys are files**, in `~/.spiritwriter/mail`, readable by that user alone. A keychain is unlocked per user as well, so it wouldn't separate agents any better.
- **Messages stay until their sender removes them**: `spiritwriter-mail prune --days 30`.
- To remove an agent: `sudo userdel -r agent-writer` deletes the user and its home folder, and `sudo rm -r /srv/agents/writer` its outbox.

It works between users on one machine. Between machines, see [`07_deliver_a_skill`](../07_deliver_a_skill/).
