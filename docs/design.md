# Design

`ccloud-tes` accepts tasks through the [GA4GH Task Execution Service (TES)](https://github.com/ga4gh/task-execution-schemas) API and runs each one on its own short-lived Carolina Cloud VM. Setup and use are covered in the [README](../README.md).

```text
Sprocket ───────────┐               Carolina Cloud API + ssh
miniwdl + plugin ───┼── TES ── ccloud-tes ────────── VM per task: Funnel worker + Docker
                    │                                       │
                    └────────── S3 burst bucket ────────────┘
```

## Main choices

- **TES, not a backend for each engine.** Sprocket has no plugin system but includes a TES backend. miniwdl needs only a small TES client. VM handling lives in one place.
- **The REST API, not the `ccloud` CLI.** The API can turn off SSH password login and skip the public IPv4 address. It also returns JSON, HTTP status codes and `Retry-After`, so there's no terminal output to parse.
- **[Funnel](https://github.com/calypr/funnel) as the worker.** On each VM, it downloads inputs, runs the containers, uploads outputs and writes events to a file. The release is pinned and its checksum is verified.
- **One VM per task.** Tasks are isolated from each other and cleanup is simple. The cost is booting, installing Docker and pulling an image for every task, so very short tasks are inefficient.

Funnel normally makes a container's filesystem read-only and keeps `/tmp` in memory. `ccloud-tes` overrides its `docker run` command, so tasks can install packages and write large temporary files to disk.

## TES API

| Endpoint | Notes |
| --- | --- |
| `GET /service-info` | Server name and TES version |
| `POST /tasks` | Validate, save, queue, return an ID |
| `GET /tasks` | Filter by tag, state and name prefix, with paging. Sprocket polls here by tag. |
| `GET /tasks/{id}` | `MINIMAL`, `BASIC` and `FULL` views |
| `POST /tasks/{id}:cancel` | Destroy the VM, then report `CANCELED` |

## Life of a task

1. **`QUEUED`:** wait until the task fits the account's CPU, memory and disk limits. If the API reports no capacity or a rate limit, keep waiting and retry.
2. **`INITIALIZING`:** create the VM, wait for SSH, then install Docker if it's missing, and Funnel.
3. **`RUNNING`:** run the worker detached, so a dropped connection doesn't stop it. Read its event file over SSH every 10 seconds.
4. **Finish:** the worker uploads outputs, including after a failed command. The server records the exit code and logs.
5. **Destroy the VM**, confirm it's gone, then report the final state.

| Outcome | TES state |
| --- | --- |
| Command ran, any exit code, with `ignore_error` set (Sprocket and the miniwdl plugin set it) | `COMPLETE` plus the exit code |
| Command failed without `ignore_error` | `EXECUTOR_ERROR` |
| Staging, image pull or setup failed | `SYSTEM_ERROR` with the message |
| VM lost, and the task was marked preemptible | `PREEMPTED`, so the engine can retry it |
| VM lost otherwise | `SYSTEM_ERROR` |

If the VM can't be destroyed within 5 minutes, the result is reported anyway. The server keeps trying to destroy the VM and logs an error.

A new VM can briefly report `shut_off` before its first boot, so that state counts as a lost VM only after the VM has booted.

## Sizing

- **vCPUs:** `cpu_cores`, default 1.
- **RAM:** `ram_gb` converted to GiB and rounded up, default 2, plus 1 GiB for the OS and Docker.
- **Disk:** the larger of 2 × `disk_gb` and 2 × input size + 20 GiB, plus 20 GiB for the OS and images. `disk_gb` is doubled because Funnel copies outputs on the VM before uploading them. Input size is included because Sprocket sends only about 1 GB when a task doesn't ask for disk.
- **Tier:** a server setting, which the miniwdl plugin can override for one task.

Tasks are admitted first come, first served. A large task at the front of the queue holds back smaller ones behind it, so it can't be starved.

## Storage

Carolina Cloud offers two kinds of S3 bucket:

| Type | Hosted by | Minimum retention |
| --- | --- | --- |
| Long-term | Wasabi | [90 days](https://docs.carolinacloud.io/pricing/storage-deletion-policy/) |
| **Burst (used here)** | Cloudflare R2 | none |

Burst buckets suit intermediate files, which are often deleted soon after they're made. R2 also supports the per-task credentials described below.

Uploaded inputs are named by content hash, so an unchanged file is reused across tasks and runs. Sprocket leaves final outputs in the bucket. The miniwdl plugin downloads them.

## Bucket access from VMs

Carolina Cloud provides one key pair per bucket, with full access. VMs don't receive it by default. Instead, the server uses it to create narrower access for each task:

| For | Credential | Allows |
| --- | --- | --- |
| Inputs | one signed link per file | reading exactly that file |
| Outputs | [temporary R2 credentials](https://developers.cloudflare.com/r2/api/s3/temporary-credentials/) | uploading to that task's output locations |

Both are created locally and expire after `--max-hours`. A signed link covers a single file, so the server lists folder inputs and signs a link for each file inside.

At startup, the server uploads a test file with temporary credentials and confirms that an upload outside the allowed folder is refused. If the bucket isn't on R2 or the check fails, the server won't start unless `--vm-credentials bucket` is set. That option gives each VM the bucket's own keys, readable only by root and kept out of task containers.

## Cleaning up

In a workflow `a -> task 1 -> b -> task 2 -> c`, the intermediate file `b` must stay in the bucket until task 2 has read it. The server can't tell when it's safe to delete, because TES shows it separate tasks and not the workflow.

The engine's run folder does have that information, so `ccloud-tes clean` works from there:

| | Sprocket | miniwdl |
| --- | --- | --- |
| How it finds the run's files | `tes_outputs`, which Sprocket writes for each attempt | the same kind of file, written by the plugin |
| What it keeps in the bucket | files listed in `outputs.json` (here `c`) | nothing, because outputs are already local |
| What it removes | `b` and all other task outputs | `b`, `c` and all other task outputs |

It refuses folders that aren't a single run and, without `--force`, runs that failed or haven't finished. For miniwdl, it also checks that the run's outputs exist locally. Uploaded inputs such as `a` may be shared between runs, so they're cleaned separately by age.

## Metadata

A local SQLite database keeps what Carolina Cloud returns about each VM as raw JSON, so fields added to the API later are kept too:

- the instance record at creation, whenever a change is seen, and just before deletion
- API errors, including the capacity details in "no room" responses
- account limits and usage, and the price list in effect

Carolina Cloud reports live CPU and memory use for containers but not VMs, so an agent on the VM samples them, along with disk use.

Passwords and keys are removed before anything is saved. Account details, including the email and billing IDs, stay in the database and out of the TES task log.

## Restarts and cost control

- **Saved state.** Each VM's name is saved before the VM is requested, so a crash can't leave one untracked.
- **On restart,** the server reconnects to running tasks and destroys VMs whose tasks have finished. It only touches VMs in its own database.
- **Deadline.** While running, the server destroys any VM that passes `--max-hours`.
- **No limit while the server is stopped.** Carolina Cloud restarts a VM that powers itself off, and its auto-stop feature covers only containers. A VM therefore can't end its own billing.
- **Killed client.** If an engine dies without canceling, its tasks run to completion and their VMs are then destroyed.

## Sprocket configuration

Sprocket doesn't expand variables in tokens or URLs, so a static `sprocket.toml` would have to hold the server token in plain text. `ccloud-tes sprocket-config` generates the configuration for each run instead, and the shell passes it to Sprocket without saving it to a file.

Sprocket accepts an empty configuration and would then use its default backend. If `sprocket-config` can't look up the bucket, it writes an error message that isn't valid TOML, so Sprocket stops.

## miniwdl plugin

For each task, the plugin:

1. uploads inputs that aren't in the bucket yet. Within a run, files downloaded from earlier tasks aren't uploaded again.
2. submits the task, and cancels it on Ctrl-C.
3. passes on stderr as the task runs.
4. downloads `work/`, stdout and stderr, then hands over to miniwdl.
5. records where the task's files are in the bucket, for `ccloud-tes clean`.

The whole `work/` directory is downloaded because miniwdl doesn't tell backends which files are outputs. `PREEMPTED` becomes miniwdl's `Interrupted`, so `preemptible` retries work.

## GPUs

GPU tasks aren't supported, for two reasons:

1. **Carolina Cloud** attaches GPUs only to containers, not VMs, and those containers can't run Docker. A GPU instance can't run a task's own image the way a VM can.
2. **Sprocket's** TES backend doesn't pass on GPU requests, so the server never learns that a task wants one.

The server rejects GPU requests that reach it, which include those from the miniwdl plugin. A GPU task from Sprocket runs without a GPU.

## Code layout

```text
src/ccloud_tes/
  __main__.py  ccloud-tes serve, token, sprocket-config, show, clean
  server.py    TES API
  runner.py    VM lifecycle, queue and recovery
  sizing.py    task to VM size, and the shared budget
  api.py       Carolina Cloud REST client and error classification
  access.py    signed links and temporary credentials
  remote.py    ssh, and Funnel's configuration
  setup.sh     prepares a VM
  agent.py     runs on the VM: starts the worker, reports events and usage
  store.py     SQLite: tasks, VMs, metadata
  clean.py     bucket cleanup
  miniwdl.py   miniwdl container backend (TES client)
```

The offline tests use a fake Carolina Cloud API. The end-to-end tests run real Sprocket, miniwdl and Funnel, with an Apple container in place of each VM and a local S3 server. That server doesn't enforce R2's temporary credentials, so only a run against a real burst bucket tests those.
