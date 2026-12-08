version 1.2

task slow {
  input { Int seconds }
  command <<<
    echo "started" >&2
    sleep ~{seconds}
    echo done > out.txt
  >>>
  output { File out = "out.txt" }
  requirements { container: "public.ecr.aws/docker/library/ubuntu:24.04" }
}
