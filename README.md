# ccloud-tes

Runs WDL tasks on [Carolina Cloud](https://carolinacloud.io), one short-lived VM per task.

`ccloud-tes` is a local server for the [GA4GH Task Execution Service (TES)](https://github.com/ga4gh/task-execution-schemas) API. [Sprocket](https://github.com/stjude-rust-labs/sprocket) uses it through its built-in TES backend, and [miniwdl](https://github.com/chanzuckerberg/miniwdl) through a plugin in this package. Task files pass through a Carolina Cloud burst bucket.

> **Early version.** On Carolina Cloud, it has run small Sprocket and miniwdl workflows, and one Sprocket workflow with 20 GB files. It hasn't run large numbers of tasks, or tasks that take hours.

This is an independent project. It isn't affiliated with, endorsed by or supported by Carolina Cloud.

## Requirements

- Python 3.10 or later, and `ssh`
- a Carolina Cloud API key in `CCLOUD_API_KEY`
- a **burst** bucket, from `ccloud buckets create --type burst`. Without `--type burst` you get a long-term bucket, which the server refuses by default.

## Install and start

From a clone of this repository:

```sh
pip install .              # for Sprocket
pip install '.[miniwdl]'   # for miniwdl, in miniwdl's environment

ccloud-tes serve --bucket my-burst-bucket
```

The server prints the bucket's endpoint and region, which miniwdl needs.

| `serve` option | Default | Meaning |
| --- | --- | --- |
| `--tier` | `general-purpose` | CPU tier, or `high-performance` |
| `--max-hours` | `24` | longest a VM may live while the server is running, up to 168. A task that runs longer fails. |
| `--vm-credentials` | `scoped` | `bucket` gives every VM the bucket's own keys. See [Security](#security). |
| `--port` | `8787` | |
| `--state-dir` | `~/.local/state/ccloud-tes` | task database, token and SSH keys |

### Stopping the server

**Stopping the server doesn't stop running tasks or their VMs. The VMs keep billing until you start it again, even after their tasks finish.** Start it with the same `--state-dir` and it reconnects to them, then destroys each one when its task is done.

Nothing else limits this. `--max-hours` is only enforced while the server runs, and a Carolina Cloud VM that powers itself off is started again within seconds. If you can't start the server, find the VMs with `ccloud list` (their names start with `tes-`) and remove them with `ccloud destroy`.

### Upgrading

Let running tasks finish before you upgrade. The server won't start if it finds a running task from a version it can't take over from.

## Sprocket

With the server running, in bash or zsh:

```sh
sprocket run -c <(ccloud-tes sprocket-config --bucket my-burst-bucket) workflow.wdl ...
```

`sprocket-config` writes the whole backend configuration, including the server token and the bucket's keys, which it gets from Carolina Cloud. It needs `CCLOUD_API_KEY`, and the same `--port` and `--state-dir` as the server if you changed them.

**Don't save its output to a file.** `<(...)` passes it straight to Sprocket. To see the settings with the secrets hidden:

```sh
sprocket config -c <(ccloud-tes sprocket-config --bucket my-burst-bucket) resolve
```

Your own `sprocket.toml` still applies, so you can keep other settings there.

- **GPU tasks run without a GPU.** Sprocket doesn't pass GPU requests to TES, so the server can't refuse them.
- **Avoid returning an input as a task output.** Inputs linked into the work folder aren't uploaded again, so Sprocket won't find them there. A `File` output fails, while `File?` and `glob()` outputs leave the file out without an error. Use the original input in later steps instead.
- **Press Ctrl-C twice to cancel.** After the first, Sprocket waits for running tasks to finish.
- **Outputs stay in the bucket.** Copy them with [`cloud-copy`](https://crates.io/crates/cloud-copy):

  ```sh
  (
    eval "$(ccloud buckets keys my-burst-bucket)"
    cloud-copy s3://my-burst-bucket/sprocket/outputs/<task>/work/c.bam c.bam
  )
  ```

  `ccloud buckets keys` prints the bucket's keys and endpoint as `export` lines. The outer parentheses keep them out of the rest of your shell session.

## miniwdl

```ini
# ~/.config/miniwdl.cfg
[scheduler]
container_backend = tes
task_concurrency = 32

[tes]
service = http://127.0.0.1:8787/ga4gh/tes/v1/
storage = s3://my-burst-bucket/miniwdl/
endpoint = <bucket endpoint>
region = <bucket region>

[file_io]
output_hardlinks = true
delete_work = success
```

miniwdl also needs the server token, and the bucket's keys in `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`:

```sh
export CCLOUD_TES_TOKEN=$(ccloud-tes token)
miniwdl run workflow.wdl ...
```

Each task's whole working directory is downloaded, not only its outputs. The `[file_io]` settings above delete the rest once the task succeeds.

The plugin supports `cpu`, `memory`, `disks`, `docker`/`container`, `preemptible` and `maxRetries`, plus `ccloud_tier` to choose a CPU tier for one task. Tasks that set `gpu: true` or `inlineDockerfile` fail.

## VM sizes

| | Size | If the task doesn't say |
| --- | --- | --- |
| vCPU | as requested | 1 |
| RAM | as requested, plus 1 GiB | 3 GiB |
| Disk | the larger of the request and 2 × inputs + 20 GiB, plus 20 GiB | 40 GiB or more |

**Request the disk space your task needs for its inputs, outputs and temporary files.** The extra 20 GiB is for the operating system and the task's image.

Tasks wait in order until they fit within your account's limits.

## Cleaning up the bucket

Intermediate files stay in the bucket, and are billed, until you remove them:

```sh
ccloud-tes clean <run folder>            # list what would be deleted
ccloud-tes clean <run folder> --delete
```

- **Sprocket:** keeps the workflow's outputs and deletes the rest. Use the run's own folder, such as `out/runs/<workflow>/_latest`. Sprocket's call cache can't reuse tasks after this.
- **miniwdl:** deletes everything the run left in the bucket, since the outputs are already local.

A failed or unfinished run needs `--force`. Local files are never deleted.

Uploaded inputs are shared between runs, so they're cleaned separately:

```sh
ccloud-tes clean --inputs --older-than 30d --bucket my-burst-bucket
```

This looks in `sprocket/inputs` and `miniwdl/inputs`. Use `--inputs-prefix` for other folders.

## What each task used

`ccloud-tes show <task ID>` prints a task's result, resource use, VM size and price, how long the VM existed, and an estimated cost. `--json` adds everything Carolina Cloud returned about the VM, except passwords and keys, along with your account details and the price list at the time.

- **The cost is an estimate:** the VM's hourly price times how long it existed. It leaves out bucket storage, and your bill may round differently.
- **Memory and CPU are sampled once a second.** Short peaks can be missed, and a task that lasts only a second or two may have no memory or CPU figures at all.

## Security

**On your computer**

- **The server token can spend your money.** The server listens only on `127.0.0.1`, but any program that has the token can start VMs on your account. Don't expose the port to a network: the connection isn't encrypted.
- **The output of `ccloud-tes sprocket-config` is secret.** It contains the server token and the bucket's keys. Pass it to Sprocket with `<(...)`, and don't save or commit it. Carolina Cloud logs each time the keys are fetched.
- **If the server token leaks,** stop the server, delete `token` from the state folder and start the server again. For miniwdl, also set `CCLOUD_TES_TOKEN` again.
- **The state folder is private.** `tasks.db` holds task commands, input URLs and logs. It also holds your Carolina Cloud account details, including your username, email, credit balance and Stripe billing IDs. Don't attach it, or the output of `ccloud-tes show --json`, to a public bug report.
- **The bucket keys that Sprocket and miniwdl use give full access to the bucket.** Use a bucket that holds nothing else.

**On the VMs**

- **Only run workflows and images you trust.** Tasks have internet access, so a malicious one could send its inputs elsewhere.
- **Each VM can reach only its own task's files in the bucket.** It gets a signed link to each input, and credentials that can only upload that task's outputs. Both expire after `--max-hours`. The server checks at startup that the bucket enforces the upload limits.
- **`--vm-credentials bucket` removes that protection.** Anyone who breaks into a VM can then read, change and delete everything in the bucket.
- **SSH trusts a new VM the first time it connects.** Someone able to intercept that first connection could pose as the VM and receive the task's files and upload credentials. Later connections to the VM must present the same host key.
- VMs accept only an SSH key made for that task. They have no password login or public IPv4 address, and never receive your Carolina Cloud API key.

VMs also keep billing while the server is stopped. See [Stopping the server](#stopping-the-server).

## Limits

- One bucket per server. Other inputs must be public `http://` or `https://` URLs.
- No GPUs or private images.
- Empty directories in task outputs are lost, because S3 doesn't store them.
- The task's whole work folder is uploaded, including scratch files. Write those to `/tmp` to keep them out of the bucket.
- Some links and special files in the work folder aren't uploaded: links to the task's inputs, broken links, links into the task's image, sockets and pipes. `ccloud-tes show` lists them.
- Output paths in a TES request can't contain wildcards. WDL's `glob()` works.

## Development

```sh
uv venv && uv pip install -e '.[test]' ruff
.venv/bin/pytest           # offline, about 30 seconds
.venv/bin/pytest -m e2e    # about 13 minutes
```

The end-to-end tests need Apple's `container`, `sprocket` and `cloud-copy`. They use a fake Carolina Cloud API and never contact the real one. The design is in [docs/design.md](docs/design.md).

## License

[MIT](LICENSE).
