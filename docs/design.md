# Design

`ccloud-tes` accepts tasks through the [GA4GH Task Execution Service (TES)](https://github.com/ga4gh/task-execution-schemas) API and runs each one on its own short-lived Carolina Cloud VM. Setup and use are covered in the [README](../README.md).

```text
Sprocket ───────────┐               Carolina Cloud API + ssh
miniwdl + plugin ───┼── TES ── ccloud-tes ────────── VM per task: worker + Docker
                    │                                       │
                    └────────── S3 burst bucket ────────────┘
```

## Main choices

- **TES, not a backend for each engine.** Sprocket has no plugin system but includes a TES backend. miniwdl needs only a small TES client. VM handling lives in one place.
- **The REST API, not the `ccloud` CLI.** The API can turn off SSH password login and skip the public IPv4 address. It also returns JSON, HTTP status codes and `Retry-After`, so there's no terminal output to parse.
- **A small worker of our own.** On each VM, one Python file downloads inputs, runs the containers and uploads outputs. It needs only Docker and Ubuntu's `boto3` package.
- **One VM per task.** Tasks are isolated from each other and cleanup is simple. The cost is booting, installing Docker and pulling an image for every task, so very short tasks are inefficient.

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
2. **`INITIALIZING`:** create the VM, wait for SSH, then install Docker and `boto3` if they're missing. The worker pulls images and downloads inputs.
3. **`RUNNING`:** run the containers in order. The worker is detached, so a dropped connection doesn't stop it. Read its status file over SSH every 10 seconds.
4. **Finish:** the worker uploads outputs, including after a failed command. The server records the exit code and logs, and checks that every uploaded file is in the bucket with the right size.
5. **Destroy the VM**, confirm it's gone, then report the final state.

| Outcome | TES state |
| --- | --- |
| Command ran, any exit code, with `ignore_error` set (Sprocket and the miniwdl plugin set it) | `COMPLETE` plus the exit code |
| Command failed without `ignore_error` | `EXECUTOR_ERROR` |
| Setup, image pull or a file transfer failed, or an output is missing | `SYSTEM_ERROR` with the message |
| VM lost, and the task was marked preemptible | `PREEMPTED`, so the engine can retry it |
| VM lost otherwise | `SYSTEM_ERROR` |

If the VM can't be destroyed within 5 minutes, the result is reported anyway. The server keeps trying to destroy the VM and logs an error.

A new VM can briefly report `shut_off` before its first boot, so that state counts as a lost VM only after the VM has booted.

## Worker

**Inputs** are downloaded over 16 connections. Each connection to R2 reached only about 40 MB/s in our tests, so bucket files over 32 MiB are downloaded in parts. An interrupted download continues from where it stopped. Files from the bucket must have the size the server saw when it signed their links.

**Containers** get the command exactly as the task gives it, with no shell in between. Their filesystem is writable and `/tmp` is on disk, so tasks can install packages and write large temporary files. Folders that hold outputs, volumes or logs are mounted whole. An input file anywhere else is mounted on its own, so it doesn't hide the image's files around it.

**Outputs** are uploaded from where they are, without a copy, once the last container has exited:

| In an output folder | What happens |
| --- | --- |
| Regular file | uploaded |
| Link to one of the task's inputs | skipped, unless the task changed the input |
| Link to anything else in the task's folders | its contents are uploaded under the link's name |
| Broken link, loop, or link into the image | skipped |
| Socket, pipe or device | skipped |

- **Links are followed as the container would see them,** so they can't lead to the VM's own files.
- **Linked inputs are recognized by file identity,** which covers symbolic links, hard links and links to whole folders. Tasks often link a large input into the work folder, and uploading it again would waste time and storage. An output that the request names as a single file is always uploaded.
- **Skipped files are noted in the task's log.**
- **If the command succeeds but an output is missing,** the task fails with `SYSTEM_ERROR`. After a failed command, the missing output is only noted.

The worker sets aside a little disk space at the start, so it can still report the result of a task that fills the disk.

## Sizing

- **vCPUs:** `cpu_cores`, default 1.
- **RAM:** `ram_gb` converted to GiB and rounded up, default 2, plus 1 GiB for the OS and Docker.
- **Disk:** the larger of `disk_gb` and 2 × input size + 20 GiB, plus 20 GiB for the OS and images. Input size is included because Sprocket sends only about 1 GB when a task doesn't ask for disk.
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

Carolina Cloud reports live CPU and memory use for containers but not VMs, so the worker samples them, along with disk use.

Passwords and keys are removed before anything is saved. Account details, including the email and billing IDs, stay in the database and out of the TES task log.

## Restarts and cost control

- **Saved state.** Each VM's name is saved before the VM is requested, so a crash can't leave one untracked.
- **On restart,** the server reconnects to running tasks and destroys VMs whose tasks have finished. It only touches VMs in its own database.
- **After an upgrade,** the server refuses to start if a version with a different worker left a task running, because it couldn't read that task's progress.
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
4. downloads `work/`, stdout and stderr. Where the task linked to an input, it puts the original file. Then it hands over to miniwdl.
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
  remote.py    ssh: prepares a VM, starts the worker and reads its status
  setup.sh     prepares a VM
  agent.py     the worker, which runs on the VM
  store.py     SQLite: tasks, VMs, metadata
  clean.py     bucket cleanup
  miniwdl.py   miniwdl container backend (TES client)
```

The offline tests use a fake Carolina Cloud API. The end-to-end tests run real Sprocket and miniwdl, with an Apple container in place of each VM and a local S3 server. That server doesn't enforce R2's temporary credentials, so only a run against a real burst bucket tests those.
