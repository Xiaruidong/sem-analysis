#!/bin/bash
# 按体积分批提交并推送 SEM 与 storage 数据(每批约 8MB,失败自动重试)
cd /d/vue_project/jinxiangshibie || exit 1
BATCH=4096  # KB
push_retry() {
  for i in $(seq 1 30); do
    if git push 2>/dev/null; then return 0; fi
    echo "   retry $i"
    sleep 30
  done
  echo "PUSH FAILED, abort"; exit 1
}
n=0; size=0; files=()
while IFS= read -r f; do
  fs=$(( $(stat -c %s "$f") / 1024 ))
  files+=("$f"); size=$((size+fs)); n=$((n+1))
  if [ $size -ge $BATCH ]; then
    git add -- "${files[@]}" || exit 1
    git commit -qm "数据:批次 $n(${size}KB,${#files[@]} 个文件)"
    echo "== push batch $n: ${size}KB / ${#files[@]} files"
    push_retry
    files=(); size=0
  fi
done < <(git ls-files --others --exclude-standard)
if [ ${#files[@]} -gt 0 ]; then
  git add -- "${files[@]}" || exit 1
  git commit -qm "数据:批次 $((n+1))(收尾)"
  echo "== push final batch: ${#files[@]} files"
  push_retry
fi
echo ALL_DONE