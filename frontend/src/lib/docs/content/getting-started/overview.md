<!--
title: Overview
description: What AI Shuffle is and what it can do
order: 1
-->

# AI Shuffle

AI Shuffle is a self-hosted workspace for AI agents, made by HobbyCoders. It runs on your own machine and uses your own AI account: Claude, OpenAI, OpenRouter, xAI Grok or a custom gateway, with a subscription sign-in or an API key. AI Shuffle includes no AI usage.

New here? Start with [Requirements](/docs/getting-started/requirements) and [First run](/docs/getting-started/first-run).

## What you can do

### Chat with agents

- Watch replies and tool use stream in as the agent works.
- Pick the model, reasoning effort and permission mode for each chat.
- Search, tag and fork chats. Chats you are working in stay in **Active** until you settle them. Settling dismisses a pending prompt. **Snooze** (next to Settle, or swipe a chat right on a touch screen) puts a chat away until a time you pick; it comes back to Active then, or sooner if it needs you, or you message it, talk to it on a call or answer its question. Until then its work carries on without bringing it back: running tasks and watches, an armed resume after a usage limit, its worktree and its waits stay as they were.
- Put chats in your own order. In **Needs you** and **Active**, drag a chat up or down among the chats of its project; on a touch screen, hold it until it lifts, then drag. With the keyboard, press Alt and the up or down arrow on a focused chat. The order is saved to your account, so your other devices show it too, and a new chat still joins at the bottom.
- Share files, generate images and media, and work in separate git worktrees.

### Agents

Agents are saved setups for how the AI behaves: their instructions, the tools they may use and the other agents they can call. Agents keep their own memory across chats. See [Agents](/docs/features/profiles).

### Projects

Projects point at folders on your machine. Browse and upload files, use git and branches, and give each project its own agents, hooks, MCP servers and memory. See [Projects](/docs/features/projects).

### Automations

Run agents on a schedule, at an interval, from a webhook or when a connector event arrives. Add budgets, approval steps and places to send the output. See [Automations](/docs/features/automations).

### Hooks

Run your own script or call a webhook at key moments, for example before a tool runs (and block it if you want). See [Hooks](/docs/features/hooks).

### MCP servers and plugins

Give agents new tools by adding MCP servers, or install plugins that bundle skills, commands, agents and servers. See [MCP servers](/docs/features/mcp-servers) and [Plugins](/docs/features/plugins).

### Connectors

Let an agent answer messages on Telegram, Discord, WhatsApp, Slack, Signal and iMessage, or give it tools for Gmail, Spotify, Philips Hue, Home Assistant and more. See [Connectors](/docs/connectors).

### Voice

Talk to a chat in a live voice call. See [Voice mode](/docs/features/voice).

### Several machines, one app

Connect several workers so they share settings, keys and chats. See [Worker network](/docs/features/worker-network).

### API

Use the REST API with API keys for your own scripts and integrations. See the [API reference](/docs/api-reference).
