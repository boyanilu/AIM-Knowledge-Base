// One isolated HTTP fixture per run. No real credentials, profile or SAG service.
import assert from "node:assert/strict";
import { readFile, writeFile, rm } from "node:fs/promises";
import { join } from "node:path";

// node tests/chain.mjs [absolute path to the isolated install's dist/cli.js]
if (process.argv.length > 3) throw new Error("Expected at most one CLI entry path");
process.env.AIMKB_CLI_TEST_ENTRY = process.argv[2] ?? "";
const { cli: entry, version, sha256 } = await import("./support/entry.mjs");
const { mockAimLocal, json, source, detail, routes } = await import("./support/aim-local.mjs");
const after = [];
const t = {after:fn=>after.push(fn)};
const dir = detail + "/documents", sid = source.id;
const doc = "item_19", control = "control_19", chunk = "chunk_19";
const image = detail + "/assets/demo.md.parsed.assets/images/fig%201.png?publication=r%2B19%3D";
const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAMAAAACCAIAAAASFvFNAAAACXBIWXMAAAPoAAAD6AG1e1JrAAAAEElEQVR4nGMQDp8NQQxwFgA6EAYfBIyzUAAAAABJRU5ErkJggg==", "base64");
const first = "批次甲的标签为蓝色圆形。";
const content = first + "\n合成样本🙂\n![图 1](" + image + ")";
const section = {source_id:sid,source_name:source.name,chunk_id:chunk,heading:"标签说明",content,rank:1,score:0.9};
const documents = new Map(), jobs = new Map(), passed=[];
const row = (id, filename) => ({id, filename, source_id:sid, content_type:"text/markdown",
  size_bytes:22, chunk_count:1, event_count:0, progress:100, created_at:source.created_at, updated_at:source.updated_at,
  status:"ready", has_publication:true, token_usage:0, error:null});
const makeJob = (id, document_id, type="process_document")=> {
  const job = {id, type, document_id, source_id:sid, status:"queued",progress:0,attempts:0,
    error:null, created_at:source.created_at, started_at:null, finished_at:null};
  jobs.set("/api/v1/jobs/"+id, job);
  return job;
};
const caps={search_strategy:"multi",search_strategies:["multi","vector"],search_strategies_disabled:{},
  image_embedding_enabled:true,max_upload_mb:2,allowed_upload_exts:[".md"]};
function serve({path,method,body},sources) {
  if(path==="/api/v1/system/capabilities") return {body:caps};
  if(path==="/api/v1/system/dsh") return {body:{defaultSourceId:sources[0]?.id??null,capabilities:["sources.list"]}};
  // A source may have saved snapshots. Existing reads still use the source ID.
  if(method==="GET" && path===routes && sources.length) {
    return {body:sources.map(row=>({...row,snapshot_count:1,active_snapshot_id:null,
      snapshot_revision:3,snapshot_operation_id:null}))};
  }
  if(path===routes||path===detail) return; // fixture handles creation and single-source reads
  if(!sources.length)return {status:404};
  if(method==="POST" && path===dir) {
    if(body?.get("file")?.name!=="test 19.md")return {status:422};
    const keep=row(control,"test 19.md");documents.set(control, keep);
    return {status:201,body:{...keep,status:"pending",job_id:makeJob("j_upload",control).id}};
  }
  if(method==="POST" && path===dir+"/ingest") {
    if(body?.text!==content || body?.title!=="演练")return {status:422};
    const item=row(doc,"演练.md");documents.set(doc,item);
    return {status:201,body:{...item,status:"pending",job_id:makeJob("j_ingest",doc).id}};
  }
  if(method==="GET" && path===dir) return {body:[...documents.values()]};
  if(method==="GET" && path===dir+"/"+doc && documents.has(doc))return {body:documents.get(doc)};
  if(method==="GET" && path===dir+"/"+doc+"/read?offset=1&limit=1")
    return {body:{document_id:doc,filename:"演练.md",offset:1,limit:1,total_lines:3,lines:[first+"\n"]}};
  if(method==="POST" && path===dir+"/"+doc+"/reprocess" && documents.has(doc))
    return {body:makeJob("j_process",doc)};
  if(method==="DELETE" && path===dir+"/"+doc && documents.has(doc)) {
    documents.get(doc).status="deleting";
    return {status:202,body:makeJob("j_cleanup",doc,"delete_document")};
  }
  if(method==="GET" && jobs.has(path)){
    const job=jobs.get(path);
    if(job.type==="delete_document") documents.delete(doc);
    return {body:{...job,status:"succeeded",document_id:job.type==="delete_document"?null:job.document_id,
      progress:1,attempts:1,finished_at:source.updated_at}};
  }
  if(method==="POST" && path==="/api/v1/search" && documents.has(doc))
    return {body:{query:body.query,sections:[{...section,content:first}],images:[{id:"i19",source_id:sid,document_id:doc,
      image_url:image,caption:"图 1",heading:"样本",score:0.8}],summary:"",events:[],entities:[],relations:[],
      source_hits:[],exploration_id:null,stats:{has_more:true,requested_strategy:"multi",effective_strategy:"vector",fallback_used:true}}};
  if(method==="GET" && path===detail+"/chunks/"+chunk) return {body:section};
  if(method==="GET" && path===image) return {headers:{"Content-Type":"image/png"},body:png};
  return {status:404};
}
let home;
t.after(async()=>{if(home)for(const name of ["test 19.md","result.png"])await rm(join(home,name),{force:true});});
try{
  const mock=await mockAimLocal(t,serve,6500,6500);
  home=mock.home;
  const run=async(...args)=>json(await mock.run("--json",...args));
  assert.equal((await run("version")).version, version);
  const created=await run("source","create",source.name);
  assert.equal(created.sourceId,sid);assert.equal(created.verified,true);passed.push("kg_create_source");
  const info=await run("capabilities");
  assert.equal(info.sourceCount,1);assert.equal(info.server.imageEmbeddingEnabled,true);passed.push("kg_status");
  assert.equal((await run("source","list"))[0].id,sid);passed.push("kg_list_sources");
  const target=["--source",sid];
  const file=join(home,"test 19.md");await writeFile(file,"Synthetic control",{flag:"wx"});
  const up=await run("document","upload",file,...target,"--wait");
  assert.equal(up.documentId,control);assert.equal(up.job.status,"succeeded");
  assert.equal(await mock.requests.find(r=>r.method==="POST"&&r.path===dir).body.get("file").text(),"Synthetic control");
  passed.push("kg_upload_file");
  const item=await run("document","ingest",...target,"--text",content,"--title","演练");
  assert.equal(item.documentId,doc);assert.equal(item.accepted,true);
  assert.equal((await run("job","wait",item.jobId,"--timeout","5000")).status,"succeeded");
  assert.equal((await run("operation","get",item.operationKey)).outcome,"confirmed");passed.push("kg_ingest_text");
  const docs=await run("document","list",...target);assert.deepEqual(docs.map(d=>d.id),[control,doc]);passed.push("kg_list_documents");
  assert.equal((await run("document","get",doc,...target)).filename,"演练.md");
  assert.equal((await run("document","status",doc,...target)).document.status,"ready");passed.push("kg_get_document");
  const s=await run("search","标签",...target,"--strategy","multi","--top-k","1");
  assert.deepEqual(mock.requests.at(-1).body,{query:"标签",source_ids:[sid],strategy:"multi",top_k:1,save_exploration:false});
  assert.equal(s.stats.effective_strategy,"vector");assert.ok(s.stats.has_more&&s.stats.fallback_used);passed.push("kg_search");
  const ref=["--evidence-ref",s.sections[0].evidence_ref];
  const page=await run("read-chunk",...ref,"--max-chars","12");
  assert.equal(page.next_offset,12);
  const end=await run("read-chunk",...ref,"--offset",String(page.next_offset));
  assert.equal(page.content+end.content,content);assert.ok(!("next_offset" in end));passed.push("kg_read");
  const path=join(home,"result.png");
  const result=await run("read-image","--url",s.images[0].image_url,"--dest",path);
  assert.equal(result.path,path);assert.equal(result.media_type,"image/png");assert.equal(result.bytes,png.length);
  assert.deepEqual(await readFile(path),png);assert.equal(mock.requests.at(-1).path,image);passed.push("kg_read_image");
  assert.equal((await run("read",doc,...target,"--offset","1","--limit","1")).lines[0],first+"\n");
  const re=await run("document","reprocess",doc,...target,"--wait");
  assert.equal(re.job.status,"succeeded");assert.equal(re.knowledgeAvailable,true);passed.push("kg_reprocess_document");
  const del=["document","delete",doc,...target];
  const before=mock.requests.length;
  json(await mock.run("--json",...del),2,"INVALID_ARGUMENT");
  assert.equal(mock.requests.length,before);
  const args=[...del,"--yes","--operation-key","mock-delete-19"];
  const queued=await run(...args);assert.equal(queued.httpStatus,202);assert.equal(queued.deletionVerified,null);
  const verified=await run(...args,"--wait");assert.equal(verified.deletionVerified,true);
  assert.deepEqual(await run("document","list",...target),[docs[0]]);
  const business=mock.writes().filter(r=>r.path!=="/api/v1/search");
  assert.deepEqual(business.map(r=>r.method+" "+r.path),["POST "+routes,"POST "+dir,"POST "+dir+"/ingest","POST "+dir+"/"+doc+"/reprocess","DELETE "+dir+"/"+doc]);
  passed.push("kg_delete_document");
  console.log(JSON.stringify({
    version, node: process.version, entry, sha256,
    transport: "isolated loopback HTTP mock", passed, requests: mock.requests.length,
    imageBytes: png.length, mutations: business.length,
  }));
} finally {
  for (const fn of after) await fn();
}
