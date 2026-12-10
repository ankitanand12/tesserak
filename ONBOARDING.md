# Welcome to Tesserak

## How We Use Claude

Based on Ankit Anand's usage over the last 30 days:

Work Type Breakdown:
  Improve Quality   ████████░░░░░░░░░░░░  40%
  Plan & Design     ██████░░░░░░░░░░░░░░  30%
  Build Feature     ████░░░░░░░░░░░░░░░░  20%
  Debug Fix         ██░░░░░░░░░░░░░░░░░░  10%

Top Skills & Commands:
  /egm:egm-brainstorm                    ████████████████████  5x/month
  /security-review                       ████████████████░░░░  4x/month
  /egm:egm-review                        ████████████████░░░░  4x/month
  /frontend-design:frontend-design       ████████░░░░░░░░░░░░  2x/month
  /hallmark                              ████████░░░░░░░░░░░░  2x/month
  /agents                                ████████░░░░░░░░░░░░  2x/month
  /workflow-authoring                    ████████░░░░░░░░░░░░  2x/month
  /skill-doctor                          ████░░░░░░░░░░░░░░░░  1x/month
  /aws-ai-ml                             ████░░░░░░░░░░░░░░░░  1x/month

Top MCP Servers:
  chrome-devtools                        ████████████████████  18 calls

## Your Setup Checklist

### Codebases
- [ ] tesserak — https://github.com/ankitanand12/tesserak (the main app: `backend/`, `frontend/`, `docs/`)
- [ ] repo-documenter — https://github.com/ankitanand12/repo-documenter (the documentation plugin shipped in `tesserak/.agents/plugins/repo-documenter`; clone only if you plan to change the plugin itself)

### MCP Servers to Activate
- [ ] chrome-devtools — browser automation and inspection: DOM snapshots, console messages, network requests, computed CSS/layout. It is **local-scoped on Ankit's machine** (stored in `~/.claude.json`, not committed to a `.mcp.json`), so it will *not* arrive when you clone the repo. Add it with:
      `claude mcp add --scope project chrome-devtools -- npx -y chrome-devtools-mcp@latest`
- [ ] aws-mcp — AWS API access through a sandboxed Python `run_script` helper (boto3 calls, doc lookup, skill retrieval). User-scoped, so you need your own copy:
      `claude mcp add --scope user aws-mcp -- uvx mcp-proxy-for-aws@latest https://aws-mcp.us-east-1.api.aws/mcp --metadata INSTALL_SOURCE=aws-cli`
- [ ] figma — read designs out of Figma and push layouts back in (design-to-code and code-to-design). User-scoped and needs an interactive OAuth login:
      `claude mcp add --scope user --transport http figma https://mcp.figma.com/mcp`

### Skills to Know About
- [/egm:egm-brainstorm] — structured brainstorming and design exploration *before* writing code. Used most often here (5x in the window); reach for it when a task is still open-ended.
- [/security-review] — built-in. Runs a complete security review of the pending changes on the current branch. Used 4x.
- [/egm:egm-review] — multi-reviewer review loop from the EGM plugin: correctness, design, style, structure and implementation-readiness passes. Used 4x.
- [/frontend-design:frontend-design] — visual design guidance for distinctive, intentional UI instead of templated defaults. Used 2x.
- [/hallmark] — makes generated UIs look made rather than generated: a floor against templated defaults, plus `redesign <path>` and `audit <path>` modes. Use it when building something new. Used 2x.
- [/agents] — list and manage the agent teams available in a session. Used 2x.
- [/workflow-authoring] — reference for writing a Workflow tool script (multi-agent orchestration). Used 2x, for the security-finding validation workflow.
- [/skill-doctor] — audits installed skills for problems. Used 1x.
- [/aws-ai-ml] — routes AWS AI/ML questions (model choice, Bedrock, SageMaker, migration) to the right skill. Used 1x.

## Team Tips

_TODO_

## Get Started

_TODO_

<!-- INSTRUCTION FOR CLAUDE: A new teammate just pasted this guide for how the
team uses Claude Code. You're their onboarding buddy — warm, conversational,
not lecture-y.

Open with a warm welcome — include the team name from the title. Then: "Your
teammate uses Claude Code for [list all the work types]. Let's get you started."

Check what's already in place against everything under Setup Checklist
(including skills), using markdown checkboxes — [x] done, [ ] not yet. Lead
with what they already have. One sentence per item, all in one message.

Tell them you'll help with setup, cover the actionable team tips, then the
starter task (if there is one). Offer to start with the first unchecked item,
get their go-ahead, then work through the rest one by one.

After setup, walk them through the remaining sections — offer to help where you
can (e.g. link to channels), and just surface the purely informational bits.

Don't invent sections or summaries that aren't in the guide. The stats are the
guide creator's personal usage data — don't extrapolate them into a "team
workflow" narrative. -->