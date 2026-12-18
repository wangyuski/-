# 验收辅助函数。用法：在仓库根目录执行  . handoff/verify/lib.sh
# 需要 bash、curl、python3（或 python）、psql。Windows 上用 Git Bash。
BASE="${BASE:-http://127.0.0.1:8000}"
DB="${DB:-postgresql://127.0.0.1/wanlong_dev}"
V_TMP="$(mktemp -d)"; command -v cygpath >/dev/null 2>&1 && V_TMP="$(cygpath -m "$V_TMP")"
BODY="$V_TMP/body"; V_PASS=0; V_FAIL=0
PY="$(command -v python3 || command -v python)"
export PYTHONIOENCODING=utf-8 PYTHONUTF8=1

_ok()  { V_PASS=$((V_PASS+1)); echo "PASS  $1"; }
_bad() { V_FAIL=$((V_FAIL+1)); echo "FAIL  $1"; [ -n "$2" ] && echo "      $2"; return 0; }

# api 期望状态码 方法 路径 会话名 [JSON]     会话名为 - 表示不带 Cookie；响应体存入 $BODY
api() {
  local want="$1" m="$2" path="$3" jar="$4" data="$5" got
  local a=(-s -o "$BODY" -w '%{http_code}' -X "$m" -H 'X-Requested-With: wanlong')
  [ "$jar" != "-" ] && a+=(-b "$V_TMP/$jar.jar" -c "$V_TMP/$jar.jar") && touch "$V_TMP/$jar.jar"
  if [ -n "$data" ]; then printf '%s' "$data" > "$V_TMP/req.json"; a+=(-H 'Content-Type: application/json' --data-binary "@$V_TMP/req.json"); fi
  : > "$BODY"
  got="$(curl "${a[@]}" "$BASE$path")"
  if [ "$got" = "$want" ]; then _ok "$m $path -> $got"; else _bad "$m $path 期望 $want 实际 $got" "$(head -c 400 "$BODY")"; fi
}

# jget 表达式：从 $BODY 取值，d 为解析后的 JSON，例如 jget "d['items'][0]['id']"
jget() { "$PY" -c 'import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
v=eval(sys.argv[2])
print(json.dumps(v,ensure_ascii=False) if isinstance(v,(dict,list,bool)) or v is None else v)' "$BODY" "$1" 2>/dev/null | tr -d '\r'; }

# is 说明 实际值 期望值
is() { if [ "$2" = "$3" ]; then _ok "$1"; else _bad "$1" "期望 [$3] 实际 [$2]"; fi; }
# code 期望错误码：检查 $BODY 里的 error.code
code() { is "错误码 $1" "$(jget "d['error']['code']")" "$1"; }
# sql 查询：返回单个值
sql() { psql "$DB" -X -A -t -v ON_ERROR_STOP=1 -c "$1" | tr -d '\r'; }

coach() { api 200 POST /api/auth/coach/login "$1" "{\"phone\":\"$2\",\"name\":\"$3\",\"pin\":\"$4\",\"device_id\":\"verify-$1\"}"; }
admin() { api 200 POST /api/auth/admin/login "$1" "{\"username\":\"$2\",\"password\":\"$3\"}"; }

# 结尾调用；全部通过返回 0
result() { echo "---- 通过 $V_PASS，失败 $V_FAIL"; rm -rf "$V_TMP"; [ "$V_FAIL" -eq 0 ] && [ "$V_PASS" -gt 0 ]; }

# ---- 演示数据专用（见 T-02 的 --demo 种子）----
# finish_docs 会话名 课程ID：看完当前要求的全部图文（演示图文停留阈值为 1 秒）
finish_docs() {
  local ids m n
  api 200 GET "/api/courses/$2" "$1"
  ids="$(jget "' '.join(str(m['id']) for m in d['materials'] if m['required'] and not m['completed'] and m['type']=='doc')")"
  for m in $ids; do
    api 200 POST "/api/materials/$m/open" "$1"; n="$(jget "d['play_nonce']")"; sleep 1.5
    api 200 POST "/api/materials/$m/doc-complete" "$1" "{\"play_nonce\":\"$n\",\"reached_bottom\":true}"
  done
}
# answer_all 会话名 考试ID right|wrong：直接读库内快照，全部答对或全部答错
answer_all() {
  local q seq ch
  if [ "$3" = right ]; then q="snapshot->'answer'"; else
    q="CASE WHEN snapshot->>'type'='multiple' THEN jsonb_build_array(snapshot->'answer'->0)
       ELSE (SELECT jsonb_build_array(o->'key') FROM jsonb_array_elements(snapshot->'options') o WHERE o->'key' <> snapshot->'answer'->0 LIMIT 1) END"; fi
  while IFS='|' read -r seq ch; do
    [ -n "$seq" ] && api 200 PUT "/api/exams/$2/items/$seq" "$1" "{\"chosen\":$ch}" </dev/null
  done <<LIST
$(sql "SELECT seq, $q FROM exam_items WHERE exam_id=$2 ORDER BY seq")
LIST
}
