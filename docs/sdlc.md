# How RootTrace covers the full software life cycle

RootTrace finds why a cloud app broke, names the evidence, and helps fix it. This page follows the life cycle (SDLC) in order, one stage after another, with proof for each.

Checked on 29 December 2026. **Done** means it is merged and was run. **In progress** means it is in an open pull request or partly finished. **Planned** means it is not built yet.

```mermaid
flowchart LR
  Plan --> Design --> Build["Build in Git"] --> Test["Test in CI"] --> Deploy["Deploy to AWS"]
  Deploy --> Monitor["Monitor with CloudWatch"] --> Analyse["RootTrace finds the cause"]
  Analyse --> Approve{"Engineer approves?"}
  Approve -- yes --> Fix["Roll back, then open a fix pull request"]
  Approve -- no --> Person["An engineer takes over"]
  Fix --> Learn["Save what worked"]
  Fix -- "fix goes through the same pipeline" --> Build
```

| Stage | Tool | Proof | Status |
| --- | --- | --- | --- |
| 1. Plan | GitHub issues | [Issues](https://github.com/Dhatri-V/RootTrace/issues?q=is%3Aissue) | Done |
| 2. Design | Architecture notes | [Decisions](architecture), [data contracts](domain-contracts.md) | Done |
| 3. Build | Git branches and pull requests | [Merged pull requests](https://github.com/Dhatri-V/RootTrace/pulls?q=is%3Apr+is%3Amerged) | Done |
| 4. Test | GitHub Actions, pytest, Ruff, mypy | [quality.yml](../.github/workflows/quality.yml), [a passing run on main](https://github.com/Dhatri-V/RootTrace/actions/runs/52361766985) | Done |
| 5. Deploy | GitHub Actions, Terraform, AWS | [shop.yml](../.github/workflows/shop.yml), [an automatic deployment](https://github.com/Dhatri-V/RootTrace/actions/runs/52359730812) | Done |
| 6. Monitor | CloudWatch logs and alarm | [#76](https://github.com/Dhatri-V/RootTrace/pull/76) | Done |
| 7a. Find the cause | RootTrace agents and evidence checks | [#77](https://github.com/Dhatri-V/RootTrace/pull/77), [#78](https://github.com/Dhatri-V/RootTrace/pull/78) | Done |
| 7b. Find the commit | Fixed matching rules | [#80](https://github.com/Dhatri-V/RootTrace/pull/80) | Done, see [the full demo](#the-full-loop-on-29-december-2026) |
| 7c. Roll back after approval | RootTrace and the shop's deploy tool | [#79](https://github.com/Dhatri-V/RootTrace/pull/79), [the demo on AWS](#one-failure-from-start-to-finish) | Done |
| 7d. Open a fix pull request | GitHub | [#88](https://github.com/Dhatri-V/RootTrace/pull/88) | Done, see [the full demo](#the-full-loop-on-29-december-2026) |
| 8a. Incident history | OLAP tables | [#87](https://github.com/Dhatri-V/RootTrace/pull/87) | Done |
| 8b. Measure accuracy | Evaluation scenarios | [Two real rounds](../evaluation/README.md#results), including the mistakes | Done |

## 1. Plan

- **User:** the DevOps engineer who is called when an app breaks.
- **Problem:** customers cannot place orders. Is it the app, the database or the server?
- **Requirements:** start by itself when the app fails, cite a real log line for every claim, change nothing without an engineer's approval, and prove that a fix worked.

## 2. Design

The shop has three small services (gateway, orders, inventory). RootTrace is a separate app that reads the shop's logs. Specialist agents check the database, VM and hypervisor layers, and a main agent writes the report. Plain code then checks the report against the evidence.

```mermaid
flowchart LR
  subgraph AWS
    Shop["Shop: gateway, orders, inventory"] --> Orders[("Live orders (OLTP)")]
    Shop --> CloudWatch["CloudWatch logs and alarm"]
  end
  subgraph RootTrace
    Agents["Database, VM and hypervisor agents"] --> Main["Main agent writes the report"]
    Main --> Checks["Plain code checks the evidence and finds the commit"]
    Checks --> Console["Console: an engineer approves"]
    Console --> History[("Incident history (OLAP)")]
  end
  CloudWatch -- "logs, secrets hidden" --> Agents
  Console -- "roll back" --> Shop
  Console -- "fix pull request" --> GitHub
  GitHub -- "test and deploy" --> Shop
```

The two kinds of data are kept apart:

- **OLTP (live transactions):** the shop's orders. Many small writes that must be fast and correct.
- **OLAP (analysis):** the incident history. Fewer, larger questions, such as "which fix worked for this error?" They are answered from their own table on the console's History page.

Keeping them apart means heavy analysis never slows down customers' orders.

## 3. Build

Each change gets its own branch and pull request. `main` is protected: a pull request needs a passing CI check and a review. During the hackathon the repository owner merged some of their own pull requests without a teammate's review.

## 4. Test

Every pull request runs lint, type checks and the full test suite. Changes to the shop also run the shop's own tests. AI answers are scripted in these tests, so they prove the checks work, not that the AI is always right.

## 5. Deploy

A push to `main` that changes the shop tests it and deploys it to AWS. No AWS keys are stored: GitHub signs in with a short-lived identity. Every deployment saves a record with the commit, author, time, changed files and affected services. One command returns to the last working version and keeps saved orders. See the [shop guide](../examples/microservices-lab/README.md).

## 6. Monitor

The shop sends its logs to CloudWatch. An alarm fires when three orders fail within a minute. RootTrace then collects the logs, CPU and memory, hides secrets, and starts one analysis.

## 7. Analyse and fix

- **Checked, not trusted:** a report that cites unknown evidence is rejected. So is one that blames an error that had already cleared. The AI must correct it, or the analysis fails.
- **Real example:** on 28 December we stopped the orders service on AWS. The AI first blamed old out-of-stock errors. RootTrace rejected that, and the accepted report named the orders service refusing connections. It took two corrections.
- **Commit matching (#80):** fixed rules, not the AI, link the failure to a recent deployment and show its commit, author and changed lines. It is a suspicion, not proof.
- **Approved rollback (#79):** fixed rules decide if a rollback is safe, one person approves, and test orders before and after show whether the shop recovered. The GitHub login is optional; without it, RootTrace must stay on a trusted network ([#36](https://github.com/Dhatri-V/RootTrace/issues/36)).
- **Fix pull request (#88):** only after a rollback has worked, and only when an engineer approves, RootTrace opens a pull request that undoes the bad commit. It never merges.

## 8. Learn

The incident history shows which fix worked for which error. The evaluation compares RootTrace with one plain Gemini request. **The two rounds do not show that RootTrace is more accurate**. The first showed a mistake, which was fixed before the second (#90). See the [results](../evaluation/README.md#results).

## One failure from start to finish

1. A developer merges a bad commit. The pipeline deploys it and records the commit.
2. Orders fail with a 503, and the CloudWatch alarm fires.
3. RootTrace collects the logs and reports the cause with evidence.
4. It names the suspected commit with its author, and shows the changed lines when they are available (#80).
5. An engineer approves the rollback. Test orders go from failed to saved.
6. RootTrace opens a fix pull request, which goes back to step 1 as a good commit (#88). An engineer approves opening it, and an engineer merges it.

**Steps 1 to 5 were run in one go on AWS with the real AI on 28 December 2026:**

| Time (UTC) | What happened |
| --- | --- |
| 21:29:00 | [A deliberately bad commit](https://github.com/Dhatri-V/RootTrace/pull/82) is merged. It passed the shop's tests, but it uses a database column that the live shop does not have |
| 21:30:32 | [GitHub has deployed it](https://github.com/Dhatri-V/RootTrace/actions/workflows/shop.yml), and orders start to fail |
| 21:31:23 | The CloudWatch alarm fires, and RootTrace starts by itself |
| About a minute later | The report names the missing column in the orders service. RootTrace had sent the first answer back because two required sections were missing |
| 21:35:59 | The rollback is approved, after all four safety checks passed |
| 21:36:21 | Recovered: three test orders failed before the rollback, and three were saved after it |

The approval was given by an AI assistant for the team, and is recorded that way. The bad commit was then [undone in `main`](https://github.com/Dhatri-V/RootTrace/pull/83) by hand, because step 6 was not built then. This is one successful run, not a measure of accuracy.

### The full loop on 29 December 2026

All six steps ran on AWS and GitHub with the real AI:

| Time (UTC) | What happened |
| --- | --- |
| 04:30:59 | [The same deliberate fault](https://github.com/Dhatri-V/RootTrace/pull/95) is merged |
| 04:31:45 | GitHub has deployed it, and orders start to fail |
| 04:32:23 | The CloudWatch alarm fires, and RootTrace starts by itself |
| 04:33:36 | The report is ready 50 seconds after the analysis starts. It names the missing column in the orders service, and the exact commit with its changed lines |
| 04:39:25 | The rollback is approved, after all four safety checks passed |
| 04:39:47 | Recovered: three test orders failed before the rollback, and three were saved after it |
| 04:39:55 | RootTrace is told to open [the fix pull request](https://github.com/Dhatri-V/RootTrace/pull/96) |
| 04:42:25 | The fix is merged after its checks passed |
| 04:43:14 | GitHub has deployed the fix, and three more test orders are saved |

The recovery time includes almost six minutes in which the finished report waited for the approval. An AI assistant gave the approvals and merged the fix for the team, with their go-ahead. The fault was known in advance, so this shows that the loop works, not how accurate it is.

## Horizontal scaling

Analysis jobs go into a queue. When it grows, more workers are added, and each job is done once.

- **Run on a laptop:** 12 incidents took 24.9 s with one worker and 8.8 s with up to three. The AI time was simulated. Try it with `python scripts/scaling_demo.py` ([#73](https://github.com/Dhatri-V/RootTrace/pull/73)).
- **Designed for AWS, not proven:** [services.tf](../deployment/terraform/services.tf) adds workers as the queue grows. It has not been load tested.

## Who would use it

- **First users:** small DevOps teams that run a few services on AWS and have no one watching them all day.
- **Growth:** each new service adds its logs and deployment records. Each new team needs its own login and data, which is not built yet ([#36](https://github.com/Dhatri-V/RootTrace/issues/36)).
- **Why not just ask an AI?** A chat prompt does not have the deployment records, cannot check its own evidence, and cannot safely undo a change.
