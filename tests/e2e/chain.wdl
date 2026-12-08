version 1.2

# a -> first -> b -> second -> c
workflow chain {
  input {
    File a
    Int exit_code = 0
  }
  call first { a }
  call second { b = first.b, folder = first.folder, exit_code }
  output {
    File c = second.c
    Directory kept = second.kept
    String who = first.who
  }
}

task first {
  input { File a }
  command <<<
    set -e
    echo "first task is running" >&2
    tr a-z A-Z < "~{a}" > "b file.txt"
    mkdir folder && echo one > folder/1 && mkdir folder/sub && echo two > folder/sub/2
    ln -s "$(command -v tr)" link-into-image
    ln -s "b file.txt" link
    echo scratch > not-an-output
    touch /opt/writable
    df /tmp | tail -1 >&2
    head -c 200000000 /dev/zero | tail -c 150000000 | { sleep 4; wc -c; } >&2
    id -un
  >>>
  output {
    File b = "b file.txt"
    Directory folder = "folder"
    String who = read_string(stdout())
  }
  requirements {
    container: "public.ecr.aws/docker/library/ubuntu:24.04"
    cpu: 1
    memory: "1 GiB"
  }
}

task second {
  input {
    File b
    Directory folder
    Int exit_code
  }
  command <<<
    cat "~{b}" ~{folder}/1 ~{folder}/sub/2 > c.txt
    mkdir kept && cp c.txt kept/copy.txt
    echo "second says hello" >&2
    exit ~{exit_code}
  >>>
  output {
    File c = "c.txt"
    Directory kept = "kept"
  }
  requirements {
    container: "public.ecr.aws/docker/library/ubuntu:24.04"
    cpu: 1
    memory: "1 GiB"
  }
}
