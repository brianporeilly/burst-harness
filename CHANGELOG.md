# CHANGELOG

Releases before v0.21.0 were made in the project's earlier, private repository;
their entries are kept without links.

<!-- version list -->

## v0.105.0 (2026-12-31)

### Bug Fixes

- **review**: A replay's reviewer can't see the commits that came later
  ([#149](https://github.com/brianporeilly/burst-harness/pull/149),
  [`f0849d3`](https://github.com/brianporeilly/burst-harness/commit/f0849d395341862dc49ff1c0b3a61cc2f3071975))

### Features

- **review**: A repo can say what is blocking in its reviews
  ([#147](https://github.com/brianporeilly/burst-harness/pull/147),
  [`95d7ebf`](https://github.com/brianporeilly/burst-harness/commit/95d7ebfb4f690035295d5be9dab2ca2633861ac2))


## v0.104.0 (2026-12-31)

### Features

- **metrics**: Keep the usage of a killed run, and Codex's share of its plan
  ([#148](https://github.com/brianporeilly/burst-harness/pull/148),
  [`ab57a7e`](https://github.com/brianporeilly/burst-harness/commit/ab57a7e4f291901077536c2035d6fa7f0c9213a0))


## v0.103.1 (2026-12-31)

### Bug Fixes

- **orchestrator**: A task is still shown when the storage its output is on hangs
  ([#146](https://github.com/brianporeilly/burst-harness/pull/146),
  [`ef37abe`](https://github.com/brianporeilly/burst-harness/commit/ef37abe45893f375d839aa99bb11412a58ff1c30))


## v0.103.0 (2026-12-31)

### Features

- **agent**: Outwait 0.7.0 in the sandbox
  ([#144](https://github.com/brianporeilly/burst-harness/pull/144),
  [`88f05d1`](https://github.com/brianporeilly/burst-harness/commit/88f05d1a7ba117311cac2b569c7f5372f952a968))

- **agent**: Ow_tell_limit, for repos whose recipes run through outwait
  ([#145](https://github.com/brianporeilly/burst-harness/pull/145),
  [`cd97a2c`](https://github.com/brianporeilly/burst-harness/commit/cd97a2c10a17f727bb93e93ee6afc26a12922820))


## v0.102.2 (2026-12-31)

### Bug Fixes

- **metrics**: Name what a Codex or Claude Code run ran on, not the harness's own engine's provider
  ([#143](https://github.com/brianporeilly/burst-harness/pull/143),
  [`2d4d480`](https://github.com/brianporeilly/burst-harness/commit/2d4d480fab827d13e437cde360574f8a73b9f9d9))


## v0.102.1 (2026-12-30)

### Bug Fixes

- **agent**: A shell call that times out also kills a command under its own timeout
  ([#142](https://github.com/brianporeilly/burst-harness/pull/142),
  [`633ec39`](https://github.com/brianporeilly/burst-harness/commit/633ec3909dce29c1fcfee29a729ed83294993fca))


## v0.102.0 (2026-12-29)

### Features

- **tasks**: Codex can review a task's PRs, by hand, in the review loop and in a replay
  ([#141](https://github.com/brianporeilly/burst-harness/pull/141),
  [`5ba72d7`](https://github.com/brianporeilly/burst-harness/commit/5ba72d78744a89ffd8d31231552e73bc3d456f15))


## v0.101.0 (2026-12-29)

### Features

- **agent**: Tell ow how long each shell call may run
  ([#140](https://github.com/brianporeilly/burst-harness/pull/140),
  [`498c339`](https://github.com/brianporeilly/burst-harness/commit/498c3394b213b72318b687105a92983916161c35))


## v0.100.1 (2026-12-29)

### Bug Fixes

- **agent**: A shell call that times out is killed in the sandbox, not just given up on
  ([#139](https://github.com/brianporeilly/burst-harness/pull/139),
  [`2040992`](https://github.com/brianporeilly/burst-harness/commit/20409926e9a37735cdfa31d288d375ca4d57aaae))


## v0.100.0 (2026-12-29)

### Features

- **agent**: Ow_note replaces the prompt's text about ow, and shell_timeout_max caps a call's
  timeout ([#138](https://github.com/brianporeilly/burst-harness/pull/138),
  [`4facef5`](https://github.com/brianporeilly/burst-harness/commit/4facef5b3c2e5e1f3d128f66e05717ec163b1514))


## v0.99.1 (2026-12-29)

### Bug Fixes

- **tasks**: Tell agents how to wait for a background command
  ([#137](https://github.com/brianporeilly/burst-harness/pull/137),
  [`592c039`](https://github.com/brianporeilly/burst-harness/commit/592c039e740a8f9cba34de973453f428a2f699ae))


## v0.99.0 (2026-12-29)

### Features

- **metrics**: What a burst used of its sandbox: memory, CPU and disk waits
  ([#136](https://github.com/brianporeilly/burst-harness/pull/136),
  [`d9b34ba`](https://github.com/brianporeilly/burst-harness/commit/d9b34ba26fe97fde46ad2efc4c239ad85052c3f0))


## v0.98.0 (2026-12-28)

### Features

- **sandbox**: A burst waits out its sandbox's image pull, up to 45 minutes
  ([#135](https://github.com/brianporeilly/burst-harness/pull/135),
  [`991a05b`](https://github.com/brianporeilly/burst-harness/commit/991a05b7354e3af5af0faecdf562ca95475d6c37))


## v0.97.0 (2026-12-28)

### Features

- **models**: Opus 5.6 by default, and reviews by Opus 5.6, Sonnet 5.6 or Fable 5.2
  ([#134](https://github.com/brianporeilly/burst-harness/pull/134),
  [`5617a99`](https://github.com/brianporeilly/burst-harness/commit/5617a99e6a4db01da3e4f10eaa35a09527b75cd0))


## v0.96.0 (2026-12-28)

### Features

- **tasks**: Side tasks, which leave a project's plan and progress files alone
  ([#133](https://github.com/brianporeilly/burst-harness/pull/133),
  [`7d0d2d0`](https://github.com/brianporeilly/burst-harness/commit/7d0d2d09c5b6f6b4721882346f229cc7e779e41a))


## v0.95.0 (2026-12-28)

### Features

- **tasks**: Notes for a task's next burst, and limited tokens that can steer a repo's tasks
  ([#132](https://github.com/brianporeilly/burst-harness/pull/132),
  [`2a98687`](https://github.com/brianporeilly/burst-harness/commit/2a9868712b9c9675e555cd7ed90e7cda4da487ec))


## v0.94.0 (2026-12-28)

### Features

- **sessions**: Claude-remote, Claude Code on a cluster used from the Claude app
  ([#130](https://github.com/brianporeilly/burst-harness/pull/130),
  [`c416851`](https://github.com/brianporeilly/burst-harness/commit/c4168515ab855f6d9e5f7d62b0b2b32acb5622ad))

- **tasks**: Conflicts with the base branch are found and resolved while the task works
  ([#131](https://github.com/brianporeilly/burst-harness/pull/131),
  [`82085aa`](https://github.com/brianporeilly/burst-harness/commit/82085aa9b8e8d7e86258968e1a54e1b7c0240d68))

### Testing

- **orchestrator**: The limited token test doesn't depend on the order of tasks made in one second
  ([#129](https://github.com/brianporeilly/burst-harness/pull/129),
  [`328dc16`](https://github.com/brianporeilly/burst-harness/commit/328dc167272031b348351ed121cc2b8622d43768))


## v0.93.0 (2026-12-27)

### Features

- **orchestrator**: Limited API tokens, for some repos and only the tasks they create
  ([#128](https://github.com/brianporeilly/burst-harness/pull/128),
  [`a67b451`](https://github.com/brianporeilly/burst-harness/commit/a67b451e6688b8a574c37da11653e440c4f34f24))


## v0.92.2 (2026-12-27)

### Bug Fixes

- **agent**: A rebased branch is pushed without force, and session start takes --agent
  ([#127](https://github.com/brianporeilly/burst-harness/pull/127),
  [`0710f7d`](https://github.com/brianporeilly/burst-harness/commit/0710f7d118d391c3f762f5887d6a423ed96aa4ee))


## v0.92.1 (2026-12-25)

### Bug Fixes

- **agent**: The cycle check counts a call that differs only in its numbers as a repeat
  ([#126](https://github.com/brianporeilly/burst-harness/pull/126),
  [`9044710`](https://github.com/brianporeilly/burst-harness/commit/9044710f44c263b9233ce6908a7627f9cbe1975d))


## v0.92.0 (2026-12-25)

### Features

- **agent**: Outwait 0.3.0 in the sandbox, and ow_hook tells ow when Claude Code runs a call in the
  background ([#125](https://github.com/brianporeilly/burst-harness/pull/125),
  [`17d2452`](https://github.com/brianporeilly/burst-harness/commit/17d2452a1923f490d30618f567edb78460671269))


## v0.91.1 (2026-12-24)

### Bug Fixes

- **agent**: Claude Code's ow_hook and prompt go by the Bash default its environment gives it
  ([#124](https://github.com/brianporeilly/burst-harness/pull/124),
  [`96fb547`](https://github.com/brianporeilly/burst-harness/commit/96fb54780ab589f8a6257152a7a4162659099fa0))


## v0.91.0 (2026-12-24)

### Bug Fixes

- **gateway**: The CA's common name fits in 64 characters, and a gateway that dies at start says why
  ([#123](https://github.com/brianporeilly/burst-harness/pull/123),
  [`5ad929b`](https://github.com/brianporeilly/burst-harness/commit/5ad929b91f9cce4d585e4c4512f6a3b648a33294))

### Features

- **agent**: Ow_hook catches an ow run of a command already running as a job
  ([#122](https://github.com/brianporeilly/burst-harness/pull/122),
  [`7aa63db`](https://github.com/brianporeilly/burst-harness/commit/7aa63db3c3f81d6776cc69ffea6d5c85ad951ada))


## v0.90.0 (2026-12-24)

### Features

- **agent**: Ow_hook sets ow's suggestions aside for a call the model gave a long timeout of its own
  ([#121](https://github.com/brianporeilly/burst-harness/pull/121),
  [`5728fc4`](https://github.com/brianporeilly/burst-harness/commit/5728fc403baa24b2e98f43bc53fe05822cd15658))


## v0.89.1 (2026-12-24)

### Bug Fixes

- **sandbox**: PID 1 is catatonit, which reaps ow's finished supervisors
  ([#120](https://github.com/brianporeilly/burst-harness/pull/120),
  [`48fec00`](https://github.com/brianporeilly/burst-harness/commit/48fec0004874c1ee0202042da23614f4e2f14de2))


## v0.89.0 (2026-12-24)

### Features

- **agent**: Skills of your own, from the harness's config, for every engine
  ([#119](https://github.com/brianporeilly/burst-harness/pull/119),
  [`ad46f02`](https://github.com/brianporeilly/burst-harness/commit/ad46f02adceda007c240b10a79193d2fe86041bd))


## v0.88.0 (2026-12-23)

### Features

- **agent**: Ow_hook checks the line's own ow waits against the shell call's timeout
  ([#118](https://github.com/brianporeilly/burst-harness/pull/118),
  [`da782fa`](https://github.com/brianporeilly/burst-harness/commit/da782fa667d18364647b2f7cfa67a83498dcd4df))


## v0.87.0 (2026-12-23)

### Features

- **agent**: Ow_hook = run, the harness runs outwait's replacement line itself
  ([#117](https://github.com/brianporeilly/burst-harness/pull/117),
  [`86bc93e`](https://github.com/brianporeilly/burst-harness/commit/86bc93e73b8a89b5121fbe981bddf7f98ff8010f))


## v0.86.0 (2026-12-23)

### Features

- **agent**: Ow_hook and shell_timeout, for measuring outwait against plain shell use
  ([#116](https://github.com/brianporeilly/burst-harness/pull/116),
  [`f0d5248`](https://github.com/brianporeilly/burst-harness/commit/f0d52483443100bb1bef787eaf1b2f796452dc18))


## v0.85.1 (2026-12-22)

### Bug Fixes

- **cache**: Prune cargo 1.100's build-dir layout, and keep the whole cache under a total
  ([#115](https://github.com/brianporeilly/burst-harness/pull/115),
  [`c563e6c`](https://github.com/brianporeilly/burst-harness/commit/c563e6c70f46d96d5bb3b1f7202aba998f6656bb))


## v0.85.0 (2026-12-21)

### Features

- **images**: A sandbox with Flutter (burst-harness-sandbox-flutter)
  ([#114](https://github.com/brianporeilly/burst-harness/pull/114),
  [`f644597`](https://github.com/brianporeilly/burst-harness/commit/f644597d444958d0270e16375285fc0fe0f7cf2b))


## v0.84.1 (2026-12-21)

### Bug Fixes

- **tasks**: Say when a burst's sandbox was evicted, not just that claude exited 137
  ([#113](https://github.com/brianporeilly/burst-harness/pull/113),
  [`75c8b1d`](https://github.com/brianporeilly/burst-harness/commit/75c8b1d1a0d09098d0d3ad8d9c047adbae224cce))


## v0.84.0 (2026-12-20)

### Features

- **orchestrator**: Start each line of a burst's output with the time it arrived
  ([#112](https://github.com/brianporeilly/burst-harness/pull/112),
  [`66d7cd7`](https://github.com/brianporeilly/burst-harness/commit/66d7cd72a97ebaa2cfbce4a9060016ac6c6de7bd))


## v0.83.0 (2026-12-14)

### Features

- **orchestrator**: Run a task as a profile, and pick any reviewer for the review loop
  ([#111](https://github.com/brianporeilly/burst-harness/pull/111),
  [`332536b`](https://github.com/brianporeilly/burst-harness/commit/332536b15453bbede4a82abcb50ac60061717048))


## v0.82.0 (2026-12-10)

### Features

- **harness**: Log what each tool call was and how it went
  ([#110](https://github.com/brianporeilly/burst-harness/pull/110),
  [`218f86e`](https://github.com/brianporeilly/burst-harness/commit/218f86ed828bf52eaef2505de0f2d84b0f582d40))


## v0.81.4 (2026-12-09)

### Bug Fixes

- **orchestrator**: Keep a burst Job's dollar signs as written
  ([#109](https://github.com/brianporeilly/burst-harness/pull/109),
  [`a11a448`](https://github.com/brianporeilly/burst-harness/commit/a11a4483774584f18868d530f22a33a099a979c2))


## v0.81.3 (2026-12-09)

### Bug Fixes

- **codex**: Let a subscription run's builds write the build cache
  ([#108](https://github.com/brianporeilly/burst-harness/pull/108),
  [`5f05fa8`](https://github.com/brianporeilly/burst-harness/commit/5f05fa84f8a47b4cf04bc9715eafdc8d76323b92))


## v0.81.2 (2026-12-09)

### Bug Fixes

- **codex**: Put the project tool where a subscription run's shell can reach it
  ([#107](https://github.com/brianporeilly/burst-harness/pull/107),
  [`4241863`](https://github.com/brianporeilly/burst-harness/commit/4241863428a4ea608716719b7fc99b84da3e231f))


## v0.81.1 (2026-12-08)

### Bug Fixes

- **codex**: Run without approvals, let the agent commit, and keep the sign-in code on screen
  ([#106](https://github.com/brianporeilly/burst-harness/pull/106),
  [`b2f7452`](https://github.com/brianporeilly/burst-harness/commit/b2f7452180112787c92b9f0d5e62d855f1c3129f))


## v0.81.0 (2026-12-07)

### Features

- **codex**: Support ChatGPT subscription auth
  ([#105](https://github.com/brianporeilly/burst-harness/pull/105),
  [`8a46cb3`](https://github.com/brianporeilly/burst-harness/commit/8a46cb32d9f973e8efffd3e50ad5a817d5d99211))


## v0.80.0 (2026-12-06)

### Features

- **harness**: Run Codex jobs and interactive sessions
  ([#104](https://github.com/brianporeilly/burst-harness/pull/104),
  [`31b9ebe`](https://github.com/brianporeilly/burst-harness/commit/31b9ebe65e65b5a21064d4670112d15143f09e18))


## v0.79.0 (2026-12-06)

### Features

- **tasks**: Run headless bursts with Codex
  ([#103](https://github.com/brianporeilly/burst-harness/pull/103),
  [`421ae35`](https://github.com/brianporeilly/burst-harness/commit/421ae354e4fd8a46652dd0ef6ff2673091caae2f))


## v0.78.0 (2026-12-05)

### Features

- **tasks**: A Claude Code reviewer can be given an effort
  ([#102](https://github.com/brianporeilly/burst-harness/pull/102),
  [`fc23584`](https://github.com/brianporeilly/burst-harness/commit/fc235845c0be5ad8df4eddb390565e4c737a9452))


## v0.77.0 (2026-12-05)

### Features

- **tasks**: A replay can bring its own instructions, leave paths out of the diff, and set its
  limits ([#101](https://github.com/brianporeilly/burst-harness/pull/101),
  [`80877c9`](https://github.com/brianporeilly/burst-harness/commit/80877c9a7f946fff9cf82daefa02174d3b906964))


## v0.76.1 (2026-12-05)

### Bug Fixes

- **tasks**: A profile's review takes turns only on its profile's model server
  ([#100](https://github.com/brianporeilly/burst-harness/pull/100),
  [`bce3a85`](https://github.com/brianporeilly/burst-harness/commit/bce3a853628cc1c7f3eb30f47798974f4a2aa7c2))


## v0.76.0 (2026-12-05)

### Bug Fixes

- **sandbox**: Say what a sandbox slow to start is doing, and wait long enough for a new image's
  pull ([#98](https://github.com/brianporeilly/burst-harness/pull/98),
  [`4f9a6cd`](https://github.com/brianporeilly/burst-harness/commit/4f9a6cd394b895fd5b7954c7e353df7b7d4035ec))

### Features

- **tasks**: Replay a review of a change as it stood, posting nothing
  ([#99](https://github.com/brianporeilly/burst-harness/pull/99),
  [`dfa9e11`](https://github.com/brianporeilly/burst-harness/commit/dfa9e11abf1c91960923c322131d7032b48f2c67))


## v0.75.0 (2026-12-05)

### Features

- **tasks**: Say what a task needs from a person, and put a checkpoint first
  ([#97](https://github.com/brianporeilly/burst-harness/pull/97),
  [`b44731a`](https://github.com/brianporeilly/burst-harness/commit/b44731aeef896458bb11e66c0d0c7fe17944cfa4))


## v0.74.2 (2026-12-04)

### Bug Fixes

- **claude-code**: A turn ended on a background job carries on, and a failed review posts nothing
  ([#96](https://github.com/brianporeilly/burst-harness/pull/96),
  [`7067cfb`](https://github.com/brianporeilly/burst-harness/commit/7067cfbca400d5bbafb30f20705b0fef81628c68))


## v0.74.1 (2026-12-03)

### Bug Fixes

- **claude-code**: Pause at a plan limit, and give the agent a git identity
  ([#95](https://github.com/brianporeilly/burst-harness/pull/95),
  [`9b6ede8`](https://github.com/brianporeilly/burst-harness/commit/9b6ede8658bfd40e088ef398263e9cf91c3f899d))


## v0.74.0 (2026-12-03)

### Features

- **tasks**: A Claude Code task's effort, passed to claude --effort
  ([#94](https://github.com/brianporeilly/burst-harness/pull/94),
  [`c3530a5`](https://github.com/brianporeilly/burst-harness/commit/c3530a5c51a06f38e8de38c02b26469d29348f67))


## v0.73.0 (2026-12-03)

### Features

- **metrics**: Gemini's paid prices, with its own cache-read rate
  ([#93](https://github.com/brianporeilly/burst-harness/pull/93),
  [`7bd3372`](https://github.com/brianporeilly/burst-harness/commit/7bd3372b2a31da3d5ca9caa3431dfe9dbe32c8c1))


## v0.72.0 (2026-12-03)

### Features

- **images**: A sandbox with .NET and Godot (burst-harness-sandbox-dotnet)
  ([#92](https://github.com/brianporeilly/burst-harness/pull/92),
  [`57c6f80`](https://github.com/brianporeilly/burst-harness/commit/57c6f8010a690ce3bddce8136b6be66eba44634a))

- **tasks**: A task's own warm pool on a cluster (task_pools)
  ([#91](https://github.com/brianporeilly/burst-harness/pull/91),
  [`538e8f0`](https://github.com/brianporeilly/burst-harness/commit/538e8f07262c8b08d182f22d2b1446672d4f528e))


## v0.71.0 (2026-12-03)

### Features

- **tasks**: A task's own forge credentials, and only its repo's forge's token
  ([#90](https://github.com/brianporeilly/burst-harness/pull/90),
  [`4dea201`](https://github.com/brianporeilly/burst-harness/commit/4dea201ed5ed1c4b191bcfdcb711d356c23b7eee))


## v0.70.0 (2026-11-29)

### Features

- **orchestrator**: Claude Code's model suggestions: its aliases, and Anthropic's list with the
  Claude token ([#89](https://github.com/brianporeilly/burst-harness/pull/89),
  [`cf740e1`](https://github.com/brianporeilly/burst-harness/commit/cf740e1ce43c931f75cb5f4d23f9d0bcdc8477c7))


## v0.69.0 (2026-11-28)

### Features

- **orchestrator**: Model suggestions from each provider, and OpenAI's own API as provider openai
  ([#88](https://github.com/brianporeilly/burst-harness/pull/88),
  [`6803bfb`](https://github.com/brianporeilly/burst-harness/commit/6803bfb542e12736836af4a027476b0fa182cbed))


## v0.68.2 (2026-11-28)

### Bug Fixes

- **models**: Retry a provider's own 5xx server error as throttling
  ([#86](https://github.com/brianporeilly/burst-harness/pull/86),
  [`f6742ef`](https://github.com/brianporeilly/burst-harness/commit/f6742ef2743158a50beb020d9364673c9b866561))


## v0.68.1 (2026-11-28)

### Bug Fixes

- **orchestrator**: The task form lists every provider from the first page load
  ([#87](https://github.com/brianporeilly/burst-harness/pull/87),
  [`ca68627`](https://github.com/brianporeilly/burst-harness/commit/ca68627ac1ee5d20e8d2748a4a01c70e5d9a9b75))


## v0.68.0 (2026-11-28)

### Features

- **models**: Gemini in the image and the orchestrator
  ([#85](https://github.com/brianporeilly/burst-harness/pull/85),
  [`b6738dc`](https://github.com/brianporeilly/burst-harness/commit/b6738dce792ce8428f64fca4b38eeddeb4b7ddf1))


## v0.67.0 (2026-11-26)

### Features

- **cache**: Prune the build cache at the start of each burst
  ([#84](https://github.com/brianporeilly/burst-harness/pull/84),
  [`be78506`](https://github.com/brianporeilly/burst-harness/commit/be7850657071e03b8bedac8d5d30f3d2c63525cc))


## v0.66.0 (2026-11-25)

### Features

- **tasks**: The review loop: each PR reviewed, changes asked for fixed by the task itself, approval
  left for a person to merge ([#83](https://github.com/brianporeilly/burst-harness/pull/83),
  [`d444a80`](https://github.com/brianporeilly/burst-harness/commit/d444a8077c2a94056390b102593bef19d66ec84b))


## v0.65.0 (2026-11-25)

### Features

- **orchestrator**: Settings as a menu of sections, one shown at a time, each list with its form
  ([#82](https://github.com/brianporeilly/burst-harness/pull/82),
  [`081cffc`](https://github.com/brianporeilly/burst-harness/commit/081cffcc1404c170bed15fb5385d51a4577f65c0))


## v0.64.0 (2026-11-25)

### Features

- **review**: A PR's review ends in a verdict, posted as the forge's reviewer so it can approve or
  request changes ([#81](https://github.com/brianporeilly/burst-harness/pull/81),
  [`bd01fa2`](https://github.com/brianporeilly/burst-harness/commit/bd01fa28b6079f6adfad7e5d38bf78173dd6e4c2))


## v0.63.2 (2026-11-25)

### Bug Fixes

- **review**: A PR's review reaches the next burst whole, the rest of a long one in a file it reads
  ([#80](https://github.com/brianporeilly/burst-harness/pull/80),
  [`dd1ef35`](https://github.com/brianporeilly/burst-harness/commit/dd1ef35043fc47f47c795b13457accc527d20125))


## v0.63.1 (2026-11-22)

### Bug Fixes

- **project**: A milestone merged with items not met moves on, the items still open under it
  ([#79](https://github.com/brianporeilly/burst-harness/pull/79),
  [`270aadc`](https://github.com/brianporeilly/burst-harness/commit/270aadc4e5a08f8a828a48528d0832e9ddcef15a))


## v0.63.0 (2026-11-22)

### Features

- **tasks**: Continue a task on another model, its model from then on
  ([#78](https://github.com/brianporeilly/burst-harness/pull/78),
  [`811d603`](https://github.com/brianporeilly/burst-harness/commit/811d6031ecf84f38cd646fb6c25cf556d4b6ec0f))


## v0.62.0 (2026-11-22)

### Features

- **tasks**: Review a task's open PR with another model, fresh context, findings as a PR comment
  ([#77](https://github.com/brianporeilly/burst-harness/pull/77),
  [`e7b7a1c`](https://github.com/brianporeilly/burst-harness/commit/e7b7a1c813b00710c63d5b1fb24e87f800c281a3))


## v0.61.0 (2026-11-22)

### Features

- **claude-code**: Compact Claude Code's conversation at 200k tokens by default, set in Settings
  ([#75](https://github.com/brianporeilly/burst-harness/pull/75),
  [`c06f6b9`](https://github.com/brianporeilly/burst-harness/commit/c06f6b98a84af87cfa1ea26cbb74d990909ed24d))

- **loops**: Notice tool calls going round in a cycle though each works
  ([#76](https://github.com/brianporeilly/burst-harness/pull/76),
  [`37d5f61`](https://github.com/brianporeilly/burst-harness/commit/37d5f61c0167681b2ac08b37e51541350aedbc5d))


## v0.60.1 (2026-11-21)

### Bug Fixes

- **sandbox**: Window-shot --until-exit, for a program that saves its own screenshot and exits
  ([#74](https://github.com/brianporeilly/burst-harness/pull/74),
  [`51a3dd8`](https://github.com/brianporeilly/burst-harness/commit/51a3dd81b243fd18308ab971d46fab6921606d02))


## v0.60.0 (2026-11-21)

### Continuous Integration

- **release**: A refused tag push after the version commit landed is tried once more
  ([#72](https://github.com/brianporeilly/burst-harness/pull/72),
  [`a9d46f4`](https://github.com/brianporeilly/burst-harness/commit/a9d46f40511e977358954275d7cbd6d9e7cc5e53))

### Features

- **agent**: View_image for the Strands engine, when its model takes images
  ([#73](https://github.com/brianporeilly/burst-harness/pull/73),
  [`eba48bd`](https://github.com/brianporeilly/burst-harness/commit/eba48bdc345c6a1879470e41e9cb0dbdb36700c2))


## v0.59.0 (2026-11-21)

### Features

- **sandbox**: Web-shot and window-shot, so an agent can see what a page or a game window draws
  ([#71](https://github.com/brianporeilly/burst-harness/pull/71),
  [`68dc527`](https://github.com/brianporeilly/burst-harness/commit/68dc527d51dbf84a2abcadb3c1ab648359c76325))


## v0.58.2 (2026-11-21)

### Bug Fixes

- **check**: The check and setup commands build in the build cache, as the agent's commands do
  ([#70](https://github.com/brianporeilly/burst-harness/pull/70),
  [`5d803d0`](https://github.com/brianporeilly/burst-harness/commit/5d803d08a68645160f3f5e101d9eeb5d3c901bf4))


## v0.58.1 (2026-11-21)

### Bug Fixes

- **orchestrator**: A burst's metrics list shows its names and values, not [object HTMLElement]
  ([#69](https://github.com/brianporeilly/burst-harness/pull/69),
  [`cc2bbd8`](https://github.com/brianporeilly/burst-harness/commit/cc2bbd8059bfa5e0d2866d55609bf4fbf99e9140))


## v0.58.0 (2026-11-21)

### Features

- **orchestrator**: A task's bursts open on their metrics, and its total on all of them
  ([#68](https://github.com/brianporeilly/burst-harness/pull/68),
  [`59a35e3`](https://github.com/brianporeilly/burst-harness/commit/59a35e34fe666b18e6334e946dd61a072efd27f3))


## v0.57.0 (2026-11-21)

### Features

- **project**: Claude Code keeps a project's record through the harness's project tool, as the
  Strands tools do ([#67](https://github.com/brianporeilly/burst-harness/pull/67),
  [`322d8d5`](https://github.com/brianporeilly/burst-harness/commit/322d8d517bcda9d5e854000aa1fe26a84ac36395))


## v0.56.4 (2026-11-21)

### Bug Fixes

- **orchestrator**: Each forge's token is a chip of its own at the top of the page, not one reading
  undefined ([#66](https://github.com/brianporeilly/burst-harness/pull/66),
  [`d4c1371`](https://github.com/brianporeilly/burst-harness/commit/d4c13715d03b0e2b419aa4fb1343080080cd465e))


## v0.56.3 (2026-11-21)

### Bug Fixes

- **orchestrator**: The New task form's Slack box is sent as ticked when it is, and is ticked by
  default each time ([#65](https://github.com/brianporeilly/burst-harness/pull/65),
  [`ff8e49d`](https://github.com/brianporeilly/burst-harness/commit/ff8e49d9dc62eaa4298d91eb8cf0bbc1f54a68be))


## v0.56.2 (2026-11-21)

### Bug Fixes

- **tasks**: After a setup task's plan is merged, its rounds build the plan instead of being given
  the setup prompt again ([#64](https://github.com/brianporeilly/burst-harness/pull/64),
  [`d565806`](https://github.com/brianporeilly/burst-harness/commit/d56580689efd57b4951676fa78bcc531d6c23890))


## v0.56.1 (2026-11-21)

### Bug Fixes

- **project**: Open items under a finished milestone survive PROGRESS.md writes, and the setup PR
  names the milestone it starts ([#63](https://github.com/brianporeilly/burst-harness/pull/63),
  [`e3c8bcf`](https://github.com/brianporeilly/burst-harness/commit/e3c8bcff1b2e2808ae2bc5fa3f0608e02b48f46a))


## v0.56.0 (2026-11-21)

### Features

- **sandbox**: Rust links with mold, and the agent is told not to put it in the repo
  ([#62](https://github.com/brianporeilly/burst-harness/pull/62),
  [`651afcc`](https://github.com/brianporeilly/burst-harness/commit/651afcc3b030956e8f7b33c710d276919bc532f3))


## v0.55.1 (2026-11-21)

### Bug Fixes

- **orchestrator**: A task's auto-continue and Slack boxes showed ticked when they were off
  ([#61](https://github.com/brianporeilly/burst-harness/pull/61),
  [`35ba6ba`](https://github.com/brianporeilly/burst-harness/commit/35ba6bab44099b6e856b9be1101fcf917c8747e7))


## v0.55.0 (2026-11-21)

### Features

- **sandbox**: Xkbcommon's X11 library and numpy in the image, and the agent told its Rust has no
  rustup ([#60](https://github.com/brianporeilly/burst-harness/pull/60),
  [`60ac202`](https://github.com/brianporeilly/burst-harness/commit/60ac202a76acad972bd4b175826ff6eb44c72648))


## v0.54.0 (2026-11-21)

### Features

- **orchestrator**: Clone a task: a new one like it, its prompt and settings changed first, starting
  from the repo alone ([#59](https://github.com/brianporeilly/burst-harness/pull/59),
  [`b553b07`](https://github.com/brianporeilly/burst-harness/commit/b553b0777ccf74a0a951181e198fb8d43c6976af))


## v0.53.0 (2026-11-20)

### Features

- **orchestrator**: The review loop: a PR's review in the next burst, a roadmap change holding
  auto-continue, the milestone on the card and in Slack
  ([#57](https://github.com/brianporeilly/burst-harness/pull/57),
  [`77094a3`](https://github.com/brianporeilly/burst-harness/commit/77094a3bb1809c9ad38fadc308090334d07a8eff))


## v0.52.0 (2026-11-20)

### Features

- **harness**: The setup round: a foundation document or a prompt turned into a project's plan,
  ending in a PR to approve ([#56](https://github.com/brianporeilly/burst-harness/pull/56),
  [`47b7fcc`](https://github.com/brianporeilly/burst-harness/commit/47b7fccb1e5b622c4830414a9b42385355c526c4))


## v0.51.0 (2026-11-20)

### Features

- **harness**: Keep the record and the docs current: a nudge, a burst sent back once to record,
  docs_style, one docs reminder ([#55](https://github.com/brianporeilly/burst-harness/pull/55),
  [`64f6ccd`](https://github.com/brianporeilly/burst-harness/commit/64f6ccdd3085b7228ebf0a48fa478cc1038b8fa7))


## v0.50.0 (2026-11-20)

### Features

- **harness**: A project's milestones: criteria ticked with evidence, the plan amended on the
  record, finishing checked, the PR written from the record
  ([#54](https://github.com/brianporeilly/burst-harness/pull/54),
  [`5832058`](https://github.com/brianporeilly/burst-harness/commit/5832058bd856a77e161f1f5bfa2e83417a90862a))


## v0.49.0 (2026-11-20)

### Documentation

- Design for projects on rails: the plan, its progress, and the tools that keep them
  ([#52](https://github.com/brianporeilly/burst-harness/pull/52),
  [`a2187af`](https://github.com/brianporeilly/burst-harness/commit/a2187afc101437244549400de632cca60dfce7fb))

### Features

- **harness**: A project's PLAN.md and PROGRESS.md as its record, kept through tools, in place of
  the task document ([#53](https://github.com/brianporeilly/burst-harness/pull/53),
  [`acb8d54`](https://github.com/brianporeilly/burst-harness/commit/acb8d54bcbf9bf90cb303946727a0c857790f1c6))


## v0.48.0 (2026-11-20)

### Features

- **harness**: Notice replies that keep restating the same summary, and tell the model it is settled
  ([#51](https://github.com/brianporeilly/burst-harness/pull/51),
  [`6cda975`](https://github.com/brianporeilly/burst-harness/commit/6cda975b9f20dd94e86e2ca05d8c687b4532345b))


## v0.47.0 (2026-11-20)

### Features

- **harness**: A note where the window cut the conversation, with the task document and git as they
  are now ([#50](https://github.com/brianporeilly/burst-harness/pull/50),
  [`3ef8aa7`](https://github.com/brianporeilly/burst-harness/commit/3ef8aa7d637fb1b6a26532a6da0c06de0ffd8346))


## v0.46.0 (2026-11-20)

### Bug Fixes

- **harness**: A smoke test and replay of a whole burst; checks always say how many failed
  ([#48](https://github.com/brianporeilly/burst-harness/pull/48),
  [`006be91`](https://github.com/brianporeilly/burst-harness/commit/006be9144ff67d500b8e07b8ef5e298e8d44051a))

### Features

- **harness**: Every burst starts from the task document and git, not the last burst's conversation
  ([#49](https://github.com/brianporeilly/burst-harness/pull/49),
  [`78ceb42`](https://github.com/brianporeilly/burst-harness/commit/78ceb42525a5ba25f34be1bfc6317d80abf79822))


## v0.45.2 (2026-11-20)

### Bug Fixes

- **harness**: A smoke test and replay of a whole burst; checks always say how many failed
  ([#48](https://github.com/brianporeilly/burst-harness/pull/48),
  [`006be91`](https://github.com/brianporeilly/burst-harness/commit/006be9144ff67d500b8e07b8ef5e298e8d44051a))


## v0.45.1 (2026-11-19)

### Bug Fixes

- **models**: A llama.cpp client for each event loop, so a kept-alive connection can't crash the
  next call ([#47](https://github.com/brianporeilly/burst-harness/pull/47),
  [`4033cc4`](https://github.com/brianporeilly/burst-harness/commit/4033cc4c7fbebd9bca571ffa40a02417bb42accb))


## v0.45.0 (2026-11-19)

### Features

- **orchestrator**: Set the review and the fallback for every task in Settings
  ([#46](https://github.com/brianporeilly/burst-harness/pull/46),
  [`a4187c5`](https://github.com/brianporeilly/burst-harness/commit/a4187c5c276b84cafe8de77f9b4af76a9a789302))


## v0.44.0 (2026-11-19)

### Bug Fixes

- **gateway**: Certificates with key identifiers, which strict verification requires
  ([#44](https://github.com/brianporeilly/burst-harness/pull/44),
  [`b9ad9fe`](https://github.com/brianporeilly/burst-harness/commit/b9ad9fef4fe337d7ab16c7b3862e38fc0420811a))

### Features

- **harness**: Fall back to Claude Code, or a profile, when the local model's server is down
  ([#45](https://github.com/brianporeilly/burst-harness/pull/45),
  [`a94cbc4`](https://github.com/brianporeilly/burst-harness/commit/a94cbc4bd7f410aed9702e5f7c5cb2683599731f))


## v0.43.3 (2026-11-19)

### Bug Fixes

- **harness**: Nothing stranded by a long check, review or sandbox deadline; Claude Code ended once
  done ([#43](https://github.com/brianporeilly/burst-harness/pull/43),
  [`da22c66`](https://github.com/brianporeilly/burst-harness/commit/da22c6681e0cb39f5f4c60d5815f3669b70d66ba))


## v0.43.2 (2026-11-18)

### Bug Fixes

- **harness**: Tell the agent its builds are cached, and not to point them elsewhere
  ([#42](https://github.com/brianporeilly/burst-harness/pull/42),
  [`ac791c5`](https://github.com/brianporeilly/burst-harness/commit/ac791c568c504ccfa367d2d4b50289188a8d0971))


## v0.43.1 (2026-11-18)

### Bug Fixes

- **harness**: A loop is stopped only when nothing new worked between its repeats
  ([#41](https://github.com/brianporeilly/burst-harness/pull/41),
  [`54b3865`](https://github.com/brianporeilly/burst-harness/commit/54b386517446da5f7beb2bb560f69b423854874e))


## v0.43.0 (2026-11-18)

### Features

- **metrics**: A transcript per burst: every message, tool and model call timed, beside the
  snapshots ([#40](https://github.com/brianporeilly/burst-harness/pull/40),
  [`b653c5c`](https://github.com/brianporeilly/burst-harness/commit/b653c5c437fe5f23f915ab5ffe37aeadd7123340))


## v0.42.0 (2026-11-18)

### Features

- **harness**: A review before the PR: review_with's profile reads the change, its findings go back
  once ([#39](https://github.com/brianporeilly/burst-harness/pull/39),
  [`f80eaeb`](https://github.com/brianporeilly/burst-harness/commit/f80eaebed7e71d87eb20ca748820e5b4ae91294b))


## v0.41.0 (2026-11-18)

### Features

- **harness**: Setup before the model: setup_command runs before each burst, its output in the first
  prompt ([#38](https://github.com/brianporeilly/burst-harness/pull/38),
  [`d6d360e`](https://github.com/brianporeilly/burst-harness/commit/d6d360e108c594d599c8fbffc396bd89655eff4b))


## v0.40.0 (2026-11-18)

### Features

- **harness**: Check before a PR: check_command must pass before finish_with_pr pushes
  ([#37](https://github.com/brianporeilly/burst-harness/pull/37),
  [`b3e5bdc`](https://github.com/brianporeilly/burst-harness/commit/b3e5bdc259e4f01dc99e126d6bce132f797b50bf))


## v0.39.0 (2026-11-18)

### Features

- **harness**: Notice a loop: the same call failing the same way is warned, then stopped
  ([#36](https://github.com/brianporeilly/burst-harness/pull/36),
  [`9ce68d4`](https://github.com/brianporeilly/burst-harness/commit/9ce68d4fb01c2ca0a64dd72ec562bcb4019594b9))


## v0.38.0 (2026-11-18)

### Features

- **metrics**: Claude Code's own usage: per model, the plan's utilization, the largest prompt
  ([#35](https://github.com/brianporeilly/burst-harness/pull/35),
  [`b96e29c`](https://github.com/brianporeilly/burst-harness/commit/b96e29ce55dbb48b9fa8a7778fc1fa6d22eed270))


## v0.37.0 (2026-11-18)

### Features

- **harness**: Budgets per burst: model calls, dollars and minutes, paused for review when reached
  ([#34](https://github.com/brianporeilly/burst-harness/pull/34),
  [`d9dc385`](https://github.com/brianporeilly/burst-harness/commit/d9dc38568942203c42bcfcf869b2efbedf4d1342))


## v0.36.0 (2026-11-18)

### Features

- **metrics**: A burst's numbers in HARNESS_RESULT and HARNESS_JOB, and the variant it ran as
  ([#31](https://github.com/brianporeilly/burst-harness/pull/31),
  [`5c8b998`](https://github.com/brianporeilly/burst-harness/commit/5c8b9985f6eea3077af2403bc9ffa24b8298e6e3))


## v0.35.0 (2026-11-18)

### Documentation

- **roadmap**: Phase 10, reliable runs and measuring harness changes
  ([#33](https://github.com/brianporeilly/burst-harness/pull/33),
  [`a424a3e`](https://github.com/brianporeilly/burst-harness/commit/a424a3eda43a520b0a82b6be28f5177a7ab7ee84))

### Features

- **agent**: The Strands agent is given the repo's AGENTS.md (or CLAUDE.md)
  ([#32](https://github.com/brianporeilly/burst-harness/pull/32),
  [`53d9313`](https://github.com/brianporeilly/burst-harness/commit/53d9313f96d600862839c0b753f2021f754b9dfa))


## v0.34.0 (2026-11-16)

### Documentation

- **roadmap**: What shipped since 2026-11-11, and what is next
  ([#29](https://github.com/brianporeilly/burst-harness/pull/29),
  [`4c2a3db`](https://github.com/brianporeilly/burst-harness/commit/4c2a3dbde553958927ad45c2b365c348d4dad5d8))

### Features

- **slack**: A task from the page or the API can be told in a direct message when a burst ends, and
  continued from its thread ([#30](https://github.com/brianporeilly/burst-harness/pull/30),
  [`0b5518f`](https://github.com/brianporeilly/burst-harness/commit/0b5518f9052a8d96522b8dc47c518b443765cabe))


## v0.33.1 (2026-11-16)

### Bug Fixes

- **orchestrator**: A cluster backend is named agent-sandbox, so warm-pool recycling starts on the
  cluster ([#28](https://github.com/brianporeilly/burst-harness/pull/28),
  [`9e5c311`](https://github.com/brianporeilly/burst-harness/commit/9e5c3118cf908fe8879dbdba2370ee283ba3bd4e))


## v0.33.0 (2026-11-16)

### Features

- **slack**: A job waiting for Accept is told to the listed users, with an Accept button
  ([#27](https://github.com/brianporeilly/burst-harness/pull/27),
  [`8b94e15`](https://github.com/brianporeilly/burst-harness/commit/8b94e154e34b77671050c3e2c9323a19df201b8a))


## v0.32.1 (2026-11-15)

### Bug Fixes

- **tasks**: A gateway error on a task's refusals goes to the log, not the page
  ([#26](https://github.com/brianporeilly/burst-harness/pull/26),
  [`73be5a7`](https://github.com/brianporeilly/burst-harness/commit/73be5a7f42238e5853bf62bdb8bf1200b5abcf28))


## v0.32.0 (2026-11-15)

### Continuous Integration

- **release**: A run overtaken by a newer merge stands down instead of failing
  ([#25](https://github.com/brianporeilly/burst-harness/pull/25),
  [`45d399b`](https://github.com/brianporeilly/burst-harness/commit/45d399bbe252599eb4966751744d6a771c58e118))

### Features

- **orchestrator**: Webhooks from GitHub and Forgejo, signed, make a merged PR or a job repo push
  seen now ([#24](https://github.com/brianporeilly/burst-harness/pull/24),
  [`1d6d4bb`](https://github.com/brianporeilly/burst-harness/commit/1d6d4bbbb784fa23bb72f926c971f0f1cd7f3481))


## v0.31.0 (2026-11-15)

### Features

- **orchestrator**: Warm pools' idle sandboxes out of date with their template are replaced, so an
  image bump needs no hand recycling ([#23](https://github.com/brianporeilly/burst-harness/pull/23),
  [`35628ca`](https://github.com/brianporeilly/burst-harness/commit/35628ca90be7eb0c532833f935deca6f341f51b2))

- **tasks**: The agent is told its sandbox's memory limit and CPUs, to keep its builds within them
  ([#22](https://github.com/brianporeilly/burst-harness/pull/22),
  [`8e2b956`](https://github.com/brianporeilly/burst-harness/commit/8e2b95663377d85e50eb1f111a44bdc509498547))


## v0.30.0 (2026-11-15)

### Features

- **jobs**: A job repo's commit that changes a job's access waits for Accept, and the job runs as
  accepted meanwhile ([#21](https://github.com/brianporeilly/burst-harness/pull/21),
  [`e40ec79`](https://github.com/brianporeilly/burst-harness/commit/e40ec7943317748141e96d786403c070ac554be6))

- **orchestrator**: Runners in Settings, picked per task, with their SSH keys granted to the runs on
  them ([#20](https://github.com/brianporeilly/burst-harness/pull/20),
  [`6d83ab3`](https://github.com/brianporeilly/burst-harness/commit/6d83ab3d70b11d1dcc859f08ed97f3f6176b2c4c))


## v0.29.0 (2026-11-15)

### Features

- **runners**: Run on hosts of your own over SSH, as a plain host or a remote podman/docker
  ([#18](https://github.com/brianporeilly/burst-harness/pull/18),
  [`3e0990a`](https://github.com/brianporeilly/burst-harness/commit/3e0990aa5f0f30d7ed19960c41f913ff9571aaa1))


## v0.28.0 (2026-11-14)

### Features

- **tasks**: A run whose sandbox ran out of memory says so, with its limit
  ([#19](https://github.com/brianporeilly/burst-harness/pull/19),
  [`38abbb3`](https://github.com/brianporeilly/burst-harness/commit/38abbb32e6ef0ac9deff19d814607e6212a38e0a))


## v0.27.0 (2026-11-14)

### Features

- **tasks**: Opt-in auto_continue starts a task's next round once its PR is merged
  ([#16](https://github.com/brianporeilly/burst-harness/pull/16),
  [`4aee7f6`](https://github.com/brianporeilly/burst-harness/commit/4aee7f6f6152361d84024b7a09db1eb9fdd1bb8a))

### Testing

- **jobs**: An unreachable model is retried without backoff, taking the suite from 8 minutes to 20s
  ([#17](https://github.com/brianporeilly/burst-harness/pull/17),
  [`1e28ab1`](https://github.com/brianporeilly/burst-harness/commit/1e28ab144edb0fb59078d20e40fefbb0e1eff295))


## v0.26.4 (2026-11-14)

### Bug Fixes

- **tasks**: A kept sandbox that is gone is replaced by a fresh claim
  ([#15](https://github.com/brianporeilly/burst-harness/pull/15),
  [`f2daf28`](https://github.com/brianporeilly/burst-harness/commit/f2daf2807514f3e5c059bbd30ca089f86a4ac8b0))


## v0.26.3 (2026-11-13)

### Bug Fixes

- **tasks**: A burst that reattaches to a kept sandbox renews the claim's deadline
  ([#14](https://github.com/brianporeilly/burst-harness/pull/14),
  [`49e3726`](https://github.com/brianporeilly/burst-harness/commit/49e37261ce1f0b76e0886f6d7619f01e28b40ebe))


## v0.26.2 (2026-11-13)

### Bug Fixes

- **tasks**: A refused push is push_failed, opens no PR, and keeps the sandbox
  ([#13](https://github.com/brianporeilly/burst-harness/pull/13),
  [`2049e8a`](https://github.com/brianporeilly/burst-harness/commit/2049e8a90783019fe6b5f23b16fff7e2cf7d7d37))


## v0.26.1 (2026-11-13)

### Bug Fixes

- **sandbox**: Claude Code 2.1.323, for the newest models
  ([#12](https://github.com/brianporeilly/burst-harness/pull/12),
  [`624ad5d`](https://github.com/brianporeilly/burst-harness/commit/624ad5da139afa934a220e992391cab861b83414))


## v0.26.0 (2026-11-12)

### Features

- **sandbox**: Rust and Bevy tooling in the sandbox image, docs.rs allowed, longer command timeouts
  ([#10](https://github.com/brianporeilly/burst-harness/pull/10),
  [`10a8e9a`](https://github.com/brianporeilly/burst-harness/commit/10a8e9a5da3b86f175c5624bd03da064bef17414))

- **tasks**: A task's own network, permissive or with hosts added, its refusals approved from the
  page, and a build cache ([#11](https://github.com/brianporeilly/burst-harness/pull/11),
  [`d75517c`](https://github.com/brianporeilly/burst-harness/commit/d75517cf7e9986b198738adac7a931bc12e23d28))


## v0.25.0 (2026-11-12)

### Features

- **git**: Forgejo repos beside GitHub, each forge's token to its own host
  ([#9](https://github.com/brianporeilly/burst-harness/pull/9),
  [`dc2750e`](https://github.com/brianporeilly/burst-harness/commit/dc2750e215d0b6cb083880c340eb6ca89ac743b0))


## v0.24.0 (2026-11-12)

### Features

- **harness**: Strands' read, write and edit tools instead of the deprecated file_editor
  ([#8](https://github.com/brianporeilly/burst-harness/pull/8),
  [`7878d2c`](https://github.com/brianporeilly/burst-harness/commit/7878d2c0bc9487ba08ef804480a70dda59a1fbba))


## v0.23.3 (2026-11-12)

### Bug Fixes

- **deps**: Strands-agents 1.64.0, so mcp is 2.3.0 with its security fixes
  ([#7](https://github.com/brianporeilly/burst-harness/pull/7),
  [`9d1f605`](https://github.com/brianporeilly/burst-harness/commit/9d1f605ff50023cf885ee0b3fc5bccf07e606ebf))


## v0.23.2 (2026-11-12)

### Bug Fixes

- **orchestrator**: Read the server is a POST behind the change header
  ([#6](https://github.com/brianporeilly/burst-harness/pull/6),
  [`2d51a8d`](https://github.com/brianporeilly/burst-harness/commit/2d51a8deeec69b4f11fd04543b6267e143cdb416))


## v0.23.1 (2026-11-12)

### Bug Fixes

- **orchestrator**: A queued task says what it waits for, a task slot or its model server
  ([#5](https://github.com/brianporeilly/burst-harness/pull/5),
  [`d3abe5c`](https://github.com/brianporeilly/burst-harness/commit/d3abe5c62605d01225a975d29cb88c258ea12285))

### Chores

- **deps-dev**: Bump pytest from 8.4.2 to 9.0.3
  ([#4](https://github.com/brianporeilly/burst-harness/pull/4),
  [`45113de`](https://github.com/brianporeilly/burst-harness/commit/45113de5c68b69f41750c5fda42c495b6700c257))


## v0.23.0 (2026-11-12)

### Features

- **mcp**: Basic auth for MCP servers, and keys sent by the engine when there is no gateway
  ([#3](https://github.com/brianporeilly/burst-harness/pull/3),
  [`207f2fc`](https://github.com/brianporeilly/burst-harness/commit/207f2fc3e47a4ce874e638261192a9a985ea0b9c))


## v0.22.0 (2026-11-12)

### Documentation

- **changelog**: Entries from the earlier private repo lose their links
  ([#1](https://github.com/brianporeilly/burst-harness/pull/1),
  [`c4172c5`](https://github.com/brianporeilly/burst-harness/commit/c4172c51e95efe273521bededd4f73e2df0e6926))

### Features

- **tasks**: Turn off Claude Code's attribution in commits and PRs, for a run or every task
  ([#2](https://github.com/brianporeilly/burst-harness/pull/2),
  [`61f81f4`](https://github.com/brianporeilly/burst-harness/commit/61f81f4686c2b50897caffb3e73c87a2ea13b146))


## v0.21.0 (2026-11-12)

### Features

- **tasks**: Rounds, so a merged PR's task carries on with Continue on a fresh branch
  ([`cceac56`](https://github.com/brianporeilly/burst-harness/commit/cceac568370022a418676c0affc984fbd21641cc))


## v0.20.0 (2026-11-12)

### Features

- **sandbox**: Rust in the sandbox image, crates.io allowed, Claude Code telemetry off

- **tasks**: Claude Code tasks run anything without asking, in their sandbox


## v0.19.1 (2026-11-12)

### Bug Fixes

- **orchestrator**: No "null" text in the task, job and run views


## v0.19.0 (2026-11-12)

### Features

- **orchestrator**: Jobs from git repos, set in Settings or ORCHESTRATOR_JOB_REPOS


## v0.18.1 (2026-11-12)

### Bug Fixes

- **jobs**: Price-watch leads with the price to buy one, with shipping

- **jobs**: The mail sorter's apply says each item's count once


## v0.18.0 (2026-11-12)

### Features

- **jobs**: Quiet runs that send nothing when there is nothing to send, and a price-watch example


## v0.17.0 (2026-11-11)

### Features

- **orchestrator**: MCP servers saved in Settings, chosen per session and per task


## v0.16.0 (2026-11-11)

### Features

- **jobs**: A run in act mode is shown what was decided on its earlier plans

- **orchestrator**: A run that names its model waits while its llama.cpp server serves another


## v0.15.0 (2026-11-11)

### Features

- **jobs**: Mail-sorter, an inbox tidied only as far as a person approves


## v0.14.0 (2026-11-11)

### Features

- **orchestrator**: Decide plans in the Jobs tab, the API and Slack, and apply once decided


## v0.13.0 (2026-11-10)

### Features

- **jobs**: Act mode, plans a person approves and an apply command that does only that


## v0.12.0 (2026-11-10)

### Features

- **jobs**: Memory between runs, [job] memory = true


## v0.11.0 (2026-11-10)

### Features

- **orchestrator**: Llama.cpp servers take turns, one run at a time and only once idle


## v0.10.0 (2026-11-09)

### Features

- **orchestrator**: /version, and the page and log say the release and commit running


## v0.9.1 (2026-11-09)

### Bug Fixes

- **orchestrator**: Settings keeps what a job names as a credential, such as an OAuth client id


## v0.9.0 (2026-11-09)

### Features

- **jobs**: A daily-brief example job, today's calendar and the mail that may need you


## v0.8.0 (2026-11-09)

### Features

- **jobs**: Harness oauth --paste, to sign in over ssh with a browser elsewhere


## v0.7.0 (2026-11-09)

### Features

- **jobs**: OAuth refresh-token secrets, and harness oauth to sign in once


## v0.6.0 (2026-11-07)

### Features

- **orchestrator**: Run jobs' runs on the burst launcher, as Kubernetes Jobs on a cluster


## v0.5.0 (2026-11-06)

### Features

- **orchestrator**: Profiles and delegate_to in Settings, and per task


## v0.4.2 (2026-11-06)

### Bug Fixes

- **harness**: A stopped run says Stopped. rather than ending in a traceback


## v0.4.1 (2026-11-06)

### Bug Fixes

- **tasks**: Stop a burst run as a Job mid-tool, as Stop does on podman


## v0.4.0 (2026-11-05)

### Features

- **orchestrator**: Keep its own records apart from the harness's state


## v0.3.0 (2026-11-05)

### Documentation

- **orchestrator**: Design for running each burst as a Kubernetes Job

- **roadmap**: Profiles and delegate_to cannot yet be set per task or in Settings

### Features

- **tasks**: On a cluster, run each burst as a Kubernetes Job

### Refactoring

- **tasks**: Run each burst through orchestrator.burst


## v0.2.0 (2026-11-05)

### Features

- **claude-code**: Claude Code leads and delegates to Strands profiles


## v0.1.2 (2026-11-05)

### Bug Fixes

- **agent**: A SIGINT stops a run at once, not when Strands' loop returns


## v0.1.1 (2026-11-05)

### Bug Fixes

- **tools**: A terminal state ends the run, however often the model calls it


## v0.1.0 (2026-11-05)

- Initial Release
