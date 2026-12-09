# Spec: replace Funnel with our own worker

**Status:** built and tested, locally and on Carolina Cloud. [The design doc](../design.md) describes the result. "Today" and "now" below mean the version with Funnel.

## Goal

Run tasks on each VM with our own small worker instead of Funnel. This removes a dependency, and the workarounds needed to make it behave the way we want.

Sprocket, miniwdl, the TES API, VM handling, `clean` and `sprocket-config` don't change.

## What goes away

| Today | With our worker |
| --- | --- |
| Download and verify Funnel, about 55 MB | Install Ubuntu's `python3-boto3`, about 7 MB |
| Funnel calls our stand-in for `docker`, so we can act before and after each container | The worker calls `docker` itself |
| An overridden `docker run` template | A plain list of arguments |
| A harmless command in place of Funnel's image pull | Nothing: we already pull images ourselves |
| Links Funnel can't upload are deleted from the task's folder | They're skipped, and the folder is left alone |
| Every output is copied before upload, so requested disk is doubled | Outputs are uploaded from where they are |
| Code that translates Funnel's settings, events and file names | One status file in our own format |
| `NOTICE`, for the adapted template | Not needed once no Funnel code is left |

## What stays

- Docker on the VM, and one VM per task
- signed links for inputs, and upload credentials limited to the task's outputs
- opening file permissions, so images can run as any user
- protecting the worker if the task runs out of memory
- sampling CPU, memory and disk

## How the worker runs a task

The worker is an extension of `agent.py`, which already runs on each VM.

1. **Pull images**, up to three tries each, as now.
2. **Create the task's folder** and any volumes it asks for.
3. **Download inputs**, over 16 connections.
4. **Run each container in order.** Stop at the first failure, unless that step has `ignore_error`.
5. **Upload outputs**, up to 8 at a time, including after a failed command.
6. **Write the result**, with a list of every uploaded file and its size.

The worker runs detached, as now. A dropped connection or a stopped server doesn't interrupt it.

## Downloads

- Uses Python's standard library. Bucket files over 32 MiB are downloaded in parts.
- An interrupted download continues from where it stopped. Each file, or part of one, gets up to 5 tries.
- Files from the bucket must match the size the server saw when it signed the link. A mismatch fails the task.
- Public `http://` and `https://` inputs are checked against the size the remote server reports, if it reports one.

## Containers

- The command is passed to Docker exactly as the task gives it, with no shell or template in between.
- The container's filesystem is writable and `/tmp` is on disk, as now.
- Folders that hold outputs, volumes or log files are mounted whole. For Sprocket and miniwdl, that means one mount containing everything.
- An input file outside those folders is mounted on its own, so it doesn't hide the image's files around it.
- stdout and stderr go to the files the task names. The last 10 kB of each is also shown live, as now.

## Outputs

| What's in an output folder | What happens |
| --- | --- |
| Regular file | uploaded |
| **Link to one of the task's inputs** | **skipped.** See [Linked inputs](#linked-inputs). |
| Link to anything else inside the task's folder | its contents are uploaded under the link's name, as now |
| Link into the image, broken link, or loop | skipped, with a note in the task's log |
| Socket, pipe or device | skipped, with a note in the task's log |
| Empty folder | lost, because S3 can't store it, as now |
| Scratch files in the work folder | uploaded, as now. TES doesn't say which files the workflow needs. |

- **A missing output file fails the task** with `SYSTEM_ERROR`, if the command succeeded. If the command failed, its own failure is reported and the missing file is noted.
- **Links are resolved as the container would see them.** They can never lead to the VM's own files.
- **No private copy is needed.** Uploads start after the last container has exited, so nothing from the task is still running to change its files.
- **WDL `glob()` outputs keep working.** The whole work folder is uploaded, and the engine matches the pattern itself. The worker never sees it.
- **Wildcards in the TES request are refused.** This is a separate TES feature, where an output path itself contains a pattern such as `/data/*.txt`. Neither Sprocket nor miniwdl uses it, even for `glob()`.

**Checked:** a local workflow that passes `glob("d/*.txt")` from one task to another worked with both engines. Both sent plain folder and file paths to TES.

## Linked inputs

Tasks often link an input into the work folder, such as `ln -s ~{bam} sample.bam`. Today that uploads a full second copy of the input. The new worker always skips it, and there's no setting to change that.

- **What counts:** any file in an output folder that is really one of the task's inputs. That covers symbolic links, hard links, and links to whole input folders. The worker compares the files themselves, not their names.
- **Changed inputs are still uploaded.** If the task modified the file through the link, it's new data. The worker compares its size and modification time with those from the download.
- **Copies are still uploaded.** A file made with `cp` is a new file.

**When a task returns the linked file as an output:**

| | Result |
| --- | --- |
| miniwdl | Works. The worker reports which links it skipped, and the plugin puts the original input in their place. |
| Sprocket, `File` output | The task fails with "does not exist" |
| Sprocket, `File?` output | **Silently empty** |
| Sprocket, `glob()` output | **Silently leaves the file out** |

Sprocket looks for its outputs in the bucket, so only a file there will satisfy it.

**We warn about this in two places:**

- **README**, in the Sprocket section:

  > **Avoid returning an input as a task output.** Inputs linked into the work folder aren't uploaded again, so Sprocket won't find them there. A `File` output fails, while `File?` and `glob()` outputs leave the file out without an error. Use the original input in later steps instead.

- **The task's log**, whenever links are skipped:

  > `not uploading sample.bam: it's a link to an input. If it's also a task output, use the original input instead.`

**Checked:** the current version uploads a linked input again with both engines. The Sprocket results come from a local test with links that were already being skipped for another reason.

## Uploads

- Uses `boto3`, which the server already depends on. It handles large files, retries and temporary credentials.
- Ubuntu 24.04 packages version 1.34.46. It installed in about 3 seconds in a local container and accepts our settings, except two checksum options that it's too old to need.
- `cloud-copy` isn't affected. `ccloud-tes` doesn't use it: the server and the miniwdl plugin already use `boto3`. We only recommend it for downloading Sprocket's final outputs, and one test uses it to check that advice.
- An upload that still fails after retries fails the task with `SYSTEM_ERROR`, and the message names the file.

## Checking the results

Before reporting success, the server compares the worker's list with the bucket. Every file must be there with the right size. If not, the task ends as `SYSTEM_ERROR` and names what's missing.

We don't do this today. It guards against the worst failure: a task that looks successful but has lost an output. It compares sizes, not contents.

## Progress

- The worker keeps one small status file: current step, times, exit codes and the latest output.
- Each poll returns the whole file. The server no longer has to track its place in an event log.
- TES states and logs look the same to Sprocket and miniwdl.

## Disk size

| | Today | Proposed |
| --- | --- | --- |
| Task requests disk | 2 × requested + 20 GiB | requested + 20 GiB |
| Task doesn't | 2 × inputs + 40 GiB | the same |

As now, the larger of the two is used. A task that requests 100 GiB gets a 120 GiB VM instead of 220 GiB. On an account with a 1000 GiB limit, the largest possible request goes from 490 to 980 GiB.

## Upgrading

A server with the new worker can't follow a task that the old version started. Let running tasks finish before upgrading. The new server refuses to start if it finds one, and says what to do.

## Code changes

| File | Change |
| --- | --- |
| `agent.py` | add downloads, containers, uploads and status; remove the `docker` stand-in |
| `setup.sh` | install `python3-boto3` instead of Funnel |
| `remote.py` | remove Funnel's version, checksums, template and settings |
| `runner.py` | read our status instead of Funnel's events; check results against the bucket |
| `miniwdl.py` | put original inputs in place of skipped links |
| `access.py` | send expected sizes with the links; remove the file name workaround |
| `sizing.py` | stop doubling requested disk |
| `server.py` | refuse wildcards in TES output paths |
| `store.py` | stop tracking the place in the event log |
| README, design doc, `NOTICE` | remove Funnel and correct the disk advice |

The worker is written from the TES specification and our own tests, not from Funnel's code.

## Build and test

1. **Worker, offline.** Run it against a fake `docker` and a local web server. Cover interrupted and truncated downloads, failed uploads, every row of the outputs table, linked inputs that were and weren't changed, missing outputs, several containers in one task, and file names with spaces, `%`, `:` and non-English characters.
2. **Server, offline.** The existing tests, plus a result that doesn't match the bucket and an old task found at startup.
3. **Local end-to-end.** All 10 existing tests must pass with no changes to what they expect. Add a `glob()` workflow and linked inputs for both engines, a multi-gigabyte output, a connection cut during a transfer, and a task that nearly fills its requested disk.
4. **Live.** The two-task example with both engines, then a workflow with about 20 GB in and out. This checks R2 uploads, transfer speed and setup time.

There won't be a setting to choose between the two, because keeping both would keep the workarounds.

## Risks

- **Lost or damaged outputs.** This is the main one. The size checks and the tests above are aimed at it.
- **Sprocket tasks that return a linked input.** Optional and `glob()` outputs would be incomplete without an error from Sprocket. This is expected to be rare, and the README and task log warn about it.
- **Bugs are ours to fix.** There's no upstream project to do it.
- **The VM's Ubuntu version could change,** and `boto3` with it. Setup would still work, but the tests cover only 24.04.

## Not included

- GPUs and private images
- reusing VMs between tasks
- choosing which files in the work folder to upload
- exact CPU and memory figures for very short tasks

## Decided

- Linked inputs are always skipped, with no setting.
- Returning a linked input as an output isn't supported with Sprocket. The README and task log warn about it.
- Broken links and links into the image are skipped with a note in the task's log. Python environments often contain links into the image.
- Wildcards in TES output paths are refused. WDL `glob()` isn't affected.
- Everything else in the work folder is still uploaded, including scratch files.

## Results on Carolina Cloud

- **Two-task example:** worked with Sprocket and miniwdl.
- **20 GB in and out, with Sprocket:** checksums matched at every step. The linked 20 GB input wasn't uploaded again.
- **Server stopped during a task:** it picked up the running task when it started again.

| 20 GB transfer | Time | Speed |
| --- | --- | --- |
| Upload | 117–124 s | 160–170 MB/s |
| Download, one connection | 545–551 s | 37 MB/s |
| Download in parts, 16 connections | 81–129 s | 155–250 MB/s |

The first version used one connection for each download, as Funnel did. That was slow, and more connections were faster almost in proportion, so large files are now split up.

Getting a VM ready took 41–91 seconds, against 39–134 seconds with Funnel, which includes pulling a small image. That's too few runs to tell them apart.
