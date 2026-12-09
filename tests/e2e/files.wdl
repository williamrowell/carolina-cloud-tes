version 1.2

workflow globs {
  call make
  call count_lines { files = make.parts }
  output {
    Array[File] parts = make.parts
    Int count = count_lines.count
  }
}

task make {
  command <<<
    mkdir d
    for i in 1 2 3; do echo $i > "d/part $i.txt"; done
    echo no > d/other.log
  >>>
  output { Array[File] parts = glob("d/*.txt") }
  requirements { container: "public.ecr.aws/docker/library/ubuntu:24.04" }
}

task count_lines {
  input { Array[File] files }
  command <<< cat ~{sep(" ", squote(files))} | wc -l >>>
  output { Int count = read_int(stdout()) }
  requirements { container: "public.ecr.aws/docker/library/ubuntu:24.04" }
}

task links {
  input { File a }
  command <<<
    ln -s "~{a}" linked.txt
    cp "~{a}" copy.txt
    wc -c < linked.txt > out.txt
  >>>
  output { File out = "out.txt" }
  requirements { container: "public.ecr.aws/docker/library/ubuntu:24.04" }
}

task return_link {
  input { File a }
  command <<< ln -s "~{a}" linked.txt >>>
  output {
    File file = "linked.txt"
    File? optional = "linked.txt"
    Array[File] globbed = glob("*.txt")
  }
  requirements { container: "public.ecr.aws/docker/library/ubuntu:24.04" }
}
