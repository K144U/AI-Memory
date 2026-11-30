"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const state = {cwd:"/", context:null, entries:[], currentFiles:[], selected:null, previewRequest:0, areas:{}, user:null, history:[], cursor:0, busy:false, editor:null, expanded:new Set(["/"]), confirm:null, vimMode:"normal", pendingKey:""};
  const commands = ["ls","cd","pwd","tree","cat","less","nano","vi","vim","mkdir","touch","mv","cp","rm","rmdir","find","grep","stat","wc","whoami","date","history","clear","help","man","refresh","exit"];
  const manuals = {
    ls:"ls [-l] [-a] [path]\nList permitted vault entries. -a includes archived managed records. No system files outside the vault are exposed.",
    cd:"cd [path]\nChange directory. / and ~ mean the vault root. Quote names containing spaces.",
    tree:"tree [path]\nShow the scoped folder tree. The file browser and tree command use real vault data.",
    cat:"cat <file.md>\nRead a Markdown body. Managed frontmatter stays protected. Generated/policy files may be read-only. less is an alias.",
    nano:"nano <file.md>\nEdit or create a Markdown file. Ctrl+S / Ctrl+O saves; Ctrl+X closes. Saving checks the version you opened. Unsaved drafts remain in this tab when a save fails.",
    vi:"vi <file.md>\nBasic Vim mode, not a full Vim installation.\nNormal: h j k l, arrows, 0, $, G, gg, x, dd.\nInsert: i, a, o. Escape returns to normal.\nCommands: :w, :q, :q!, :wq, :x.\nCtrl+S saves. Advanced Vim commands/plugins are not emulated.",
    mkdir:"mkdir [-p] <directory>\nCreate an area at /, or nested folders in an existing area. Existing directories are safe to retry. Scope permission is checked on the server.",
    touch:"touch <file.md>\nCreate an empty ordinary Markdown note. Existing files are left unchanged.",
    mv:"mv <source> <destination>\nRename/move files or custom folders within one area. Destination must not exist. Area roots, policy and system-record folders are protected. Record IDs are preserved. Path-based wiki links are not automatically rewritten.",
    cp:"cp <source.md> <destination.md>\nCopy an ordinary Markdown note in the same area. Managed record identity cannot be cloned; ask your agent to create a sourced record instead. Recursive copy is not supported.",
    rm:"rm <file.md>\nAsks for confirmation. Managed memories/tasks are archived; ordinary notes move to the area's Trash folder. History and source events are retained. This is not permanent forgetting.",
    rmdir:"rmdir <directory>\nRemove an empty custom folder. Nonempty folders and area roots are refused. No recursive deletion.",
    find:"find [path] [name]\nFind paths by case-insensitive name. Results are limited to the permitted vault.",
    grep:"grep [-i] <text> <file.md>\nFind literal text in one Markdown body; shows matching line numbers. Regex pipelines and host commands are not executed.",
    stat:"stat <path>\nShow file information, revision and scope, or directory entry count.",
    wc:"wc <file.md>\nShow line, word and character counts for a Markdown body.",
    memory:"New ordinary notes remain plain Markdown, not automatically accepted facts or decisions. Saves are captured with scoped source events and session summaries. Agents can browse them with vault_list/vault_read; structured memory/task edits use the existing APIs. PROFILE.md is editable. Protected frontmatter is not edited in this terminal.",
    help:"Keyboard: j/k or arrows move, Enter/l opens, h/Backspace goes to parent, e edits, : enters a command, Esc returns to files. Function keys are listed at the bottom.\n\nThis is a vault terminal, not a host shell. Commands operate inside the memory vault with the selected profile's permissions. No sudo, processes, scripts, pipes, redirection or arbitrary shell execution. Try man memory for the storage model."
  };
  class ApiError extends Error {constructor(message,code){super(message);this.code=code;}}
  function key(){return crypto.randomUUID();}
  async function post(path,body){
    const response=await fetch(path,{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-Ghostshell-UI":"1"},body:JSON.stringify(body)});
    const data=await response.json();
    if(!response.ok||data.ok===false) throw new ApiError(data.error?.message||"Request failed",data.error?.code);
    return data;
  }
  async function api(operation,input={},idempotency=key()){
    const result=await post("/v1/ops",{operation,input,context_id:state.context,idempotency_key:idempotency});return result.data;
  }
  function resolve(value="."){
    let parts=value.startsWith("/")||value.startsWith("~")?[]:state.cwd.split("/").filter(Boolean);
    value=value.replace(/^~(?=\/|$)/,"");
    for(const part of value.split("/")){if(!part||part===".")continue;if(part===".."){parts.pop();continue;}parts.push(part);}
    return "/"+parts.join("/");
  }
  function parent(path){return path.slice(0,path.lastIndexOf("/"))||"/";}
  function split(line){
    const args=[];let word="",quote=null,escaped=false,started=false;
    for(const ch of line){
      if(escaped){word+=ch;escaped=false;started=true;continue;}
      if(ch==="\\"&&quote!=="'"){escaped=true;started=true;continue;}
      if(quote){if(ch===quote)quote=null;else word+=ch;continue;}
      if(ch==="'"||ch==='"'){quote=ch;started=true;continue;}
      if(/\s/.test(ch)){if(started){args.push(word);word="";started=false;}}else{word+=ch;started=true;}
    }
    if(quote||escaped)throw new Error("Unclosed quote or escape");if(started)args.push(word);return args;
  }
  function output(text,kind="",command){
    const item=document.createElement("div");item.className="output-entry";
    if(command!==undefined){const echo=document.createElement("div");echo.className="command-echo";echo.textContent=`you@ghostshell ${state.cwd=== "/"?"~":"~"+state.cwd} ❯ ${command}`;item.append(echo);}
    const pre=document.createElement("pre");pre.className="output-text "+kind;pre.textContent=text;item.append(pre);$("output").append(item);
    if(kind==="error"||!command||/^(man|help|ls|tree|find|grep|wc|stat|whoami|date|pwd|history|rm)\b/.test(command))showLog(true);
    if(text.trim())$("status-note").textContent=text.split("\n")[0];
    while($("output").children.length>120)$("output").firstElementChild.remove();
    scroll();return item;
  }
  function scroll(){$("terminal-scroll").scrollTop=$("terminal-scroll").scrollHeight;}
  function showLog(value){$("transcript").hidden=!value;}
  function focusFiles(){
    $("ui-mode").textContent="NORMAL";
    const selected=document.querySelector(".file-row.selected");(selected||$("files")).focus();
  }
  function startCommand(value=""){
    if(state.editor||!state.user)return;
    $("command-input").value=value;$("command-input").focus();$("command-input").setSelectionRange(value.length,value.length);$("ui-mode").textContent="COMMAND";
  }
  function renderFiles(){
    const files=$("files");files.replaceChildren();$("file-count").textContent=String(state.currentFiles.length);
    if(!state.currentFiles.length){const empty=document.createElement("div");empty.className="empty-list";empty.textContent="(empty)";files.append(empty);}
    for(const entry of state.currentFiles){
      const row=document.createElement("button");row.type="button";row.role="option";row.className="file-row"+(entry.directory?" directory":"")+(entry.path===state.selected?.path?" selected":"");row.tabIndex=entry.path===state.selected?.path?0:-1;
      row.setAttribute("aria-label",entry.path);row.setAttribute("aria-selected",String(entry.path===state.selected?.path));
      const name=document.createElement("span");name.className="file-name";name.textContent=(entry.directory?"/ ":"  ")+entry.name;
      const size=document.createElement("span");size.className="file-size";size.textContent=entry.directory?"<DIR>":entry.bytes<1024?String(entry.bytes):Math.ceil(entry.bytes/1024)+"K";
      row.append(name,size);row.addEventListener("click",()=>selectEntry(entry));row.addEventListener("dblclick",()=>openSelection());files.append(row);
    }
  }
  function preview(file){
    $("preview-title").textContent="3 "+file.path.split("/").pop();
    $("preview-meta").textContent=`${file.scope_id} | ${file.metadata.type||file.kind} | ${file.editable?"body editable":"read-only"}${file.metadata.revision?" | rev "+file.metadata.revision:""}`;
    $("preview").textContent=file.text||"(empty file)";$("preview-edit").hidden=!file.editable||!state.user?.can_write;
  }
  async function selectEntry(entry){
    state.selected=entry;renderFiles();const request=++state.previewRequest;$("preview-edit").hidden=true;
    try{
      if(entry.directory){const listing=await api("vault_list",{path:entry.path});if(request!==state.previewRequest)return;$("preview-title").textContent="3 "+entry.name+"/";$("preview-meta").textContent=`${entry.scope_id} | directory | Enter opens`;
        $("preview").textContent=listing.entries.map(e=>(e.directory?"/ ":"  ")+e.name).join("\n")||"(empty directory)";
      }else{const file=await read(entry.path);if(request!==state.previewRequest)return;preview(file);}
    }catch(error){if(request===state.previewRequest){$("preview-title").textContent="3 PREVIEW";$("preview-meta").textContent=entry.path;$("preview").textContent=error.message;}}
  }
  async function loadCurrent(preferred){
    const listing=await api("vault_list",{path:state.cwd});state.currentFiles=listing.entries;
    const selected=state.currentFiles.find(e=>e.path===preferred)||(state.cwd==="/"?state.currentFiles.find(e=>e.path==="/PROFILE.md"):null)||state.currentFiles[0];
    if(selected)await selectEntry(selected);else{state.selected=null;renderFiles();$("preview").textContent="(empty directory)";$("preview-meta").textContent=state.cwd;$("preview-title").textContent="3 PREVIEW";$("preview-edit").hidden=true;}
  }
  async function navigate(path,preferred){
    await api("vault_list",{path});state.cwd=path;let ancestor=path;
    while(ancestor!=="/"){state.expanded.add(ancestor);ancestor=parent(ancestor);}
    renderTree();await loadCurrent(preferred);prompt();showLog(false);$("browser-panes").classList.remove("mobile-preview");focusFiles();
  }
  async function openSelection(){
    if(!state.selected||state.busy||state.editor)return;
    if(state.selected.directory)await navigate(state.selected.path);
    else{await selectEntry(state.selected);$("browser-panes").classList.add("mobile-preview");$("preview").focus();}
  }
  async function editSelection(){
    if(state.editor||!state.selected)return;
    if(state.selected.directory)startCommand("nano ");else await openEditor(state.selected.path,"nano");
  }
  function prompt(){
    $("prompt-label").querySelector(".prompt-path").textContent=state.cwd==="/"?" ~":" ~"+state.cwd;
    $("current-location").textContent="/vault"+(state.cwd==="/"?"":state.cwd);
    $("command-input").disabled=!state.user||state.busy;
  }
  async function refresh(){
    const list=await api("vault_list",{path:"/",recursive:true});state.entries=list.entries;
    state.areas=(await api("list_areas")).areas;renderTree();await loadCurrent(state.selected?.path);
    $("status-note").textContent=list.truncated?"tree limited · use ls by directory":"vault filesystem";
  }
  function renderTree(){
    const tree=$("file-tree");tree.replaceChildren();
    for(const entry of state.entries){
      let ancestor=parent(entry.path),visible=true;
      while(ancestor!=="/"){if(!state.expanded.has(ancestor)){visible=false;break;}ancestor=parent(ancestor);}
      if(!visible)continue;
      const row=document.createElement("button");row.type="button";row.className="tree-row"+(entry.directory?" directory":"")+(entry.archived?" archived":"")+(entry.path===state.cwd?" active":"");
      row.style.paddingLeft=(17+(entry.path.split("/").length-2)*14)+"px";row.setAttribute("aria-label",entry.path);
      const icon=document.createElement("span");icon.className="tree-icon";icon.textContent=entry.directory?(state.expanded.has(entry.path)?"▾":"▸"):"·";
      const name=document.createElement("span");name.className="tree-name";name.textContent=entry.name;row.append(icon,name);
      row.addEventListener("click",async()=>{
        if(state.editor)return;
        if(entry.directory){if(state.expanded.has(entry.path))state.expanded.delete(entry.path);else state.expanded.add(entry.path);await navigate(entry.path);}
        else await navigate(parent(entry.path),entry.path);
        if(!entry.directory)$("sidebar").classList.remove("mobile-open");
      });tree.append(row);
    }
  }
  async function read(path){return api("vault_read",{path});}
  async function showFile(path,command){
    const file=await read(path);state.selected=state.entries.find(e=>e.path===path)||{path,directory:false,name:path.split("/").pop()};renderFiles();preview(file);showLog(false);$("browser-panes").classList.add("mobile-preview");output("Opened "+path,"",command);
  }
  async function draft(path){
    try{return await read(path);}catch(error){
      if(error.code!=="not_found_or_unavailable")throw error;
      await api("vault_list",{path:parent(path)});
      const first=path.split("/").filter(Boolean)[0];const area=Object.entries(state.areas).find(([,v])=>v.folder===first);
      if(!area||!path.toLowerCase().endsWith(".md"))throw new Error("Create Markdown notes inside a registered area");
      return {path,text:"",sha256:null,scope_id:area[0],editable:true,record_id:null,kind:"note",metadata:{}};
    }
  }
  async function saveFile(file,text,command){
    if(!state.user.can_write)throw new Error("This profile is read-only");
    if(text.length>200000)throw new Error("Maximum text length is 200,000 characters");
    if(file.record_id&&!text.trim())throw new Error("Managed records need a body; use rm to archive instead");
    let session=null,saved=false;
    try{
      session=(await api("start_session",{source_application:"ghostshell-terminal",capture_coverage:"partial_events",scope_id:file.scope_id,title:"Terminal edit: "+file.path})).session_id;
      const capture=await api("append_events",{session_id:session,events:[{speaker:"user",content:`${command}\nUser requests saving the following Markdown body to ${file.path}:\n\n${text}`} ]});
      const source=capture.accepted_ids[0];
      if(file.record_id){
        const sources=[...(file.metadata.sources||[]),{record_id:source}];
        await api(file.kind==="task"?"update_task":"update_memory",{record_id:file.record_id,expected_revision:file.metadata.revision,changes:{body:text,sources},reason:"Edited by the vault terminal"});
      }else await api("vault_write",{path:file.path,text,expected_hash:file.sha256,source_event_id:source});
      saved=true;
    }finally{
      if(session){try{await api("end_session",{session_id:session});}catch(error){if(!saved)console.warn("Capture close failed");else output("File saved; capture closure needs attention: "+error.message,"error");}}
    }
    return read(file.path);
  }
  async function openEditor(path,mode){
    if(state.editor){if(!(await closeEditor()))return;}
    const file=await draft(path);if(!file.editable)throw new Error("This file is generated or read-only; use cat to read it");
    if(!state.user.can_write)throw new Error("This profile is read-only");
    state.editor={...file,original:file.text,mode};state.vimMode=mode==="nano"?"insert":"normal";state.pendingKey="";
    $("editor-path").textContent=file.path;$("editor-text").value=file.text;$("editor-info").textContent=`${file.scope_id} · ${file.record_id?"managed record · frontmatter protected":"Markdown body"} · version checked on save`;
    $("editor").hidden=false;document.querySelector(".terminal-pane").classList.add("editing");$("editor-message").textContent="";$("editor-message").className="";$("sidebar").classList.remove("mobile-open");updateEditor();$("editor-text").focus();
  }
  function updateEditor(){
    if(!state.editor)return;const text=$("editor-text").value;
    $("dirty").hidden=text===state.editor.original;
    $("line-numbers").textContent=Array.from({length:text.split("\n").length},(_,i)=>i+1).join("\n");
    $("editor-mode").textContent=state.editor.mode==="nano"?"NANO":state.vimMode.toUpperCase();
    $("editor-shortcuts").textContent=state.editor.mode==="nano"?"^S save · ^O save · ^X close":state.vimMode==="normal"?"i insert · :w save · :q close":"Esc normal · ^S save";
    $("editor-text").readOnly=state.editor.mode!=="nano"&&state.vimMode==="normal";
    $("ui-mode").textContent=state.editor.mode==="nano"?"NANO":state.vimMode.toUpperCase();
  }
  async function save(){
    if(!state.editor||state.busy)return false;state.busy=true;$("editor-save").disabled=true;$("editor-text").disabled=true;
    $("editor-message").className="";$("editor-message").textContent="Saving...";
    try{
      const value=$("editor-text").value;const file=await saveFile(state.editor,value,`${state.editor.mode} ${state.editor.path}`);
      Object.assign(state.editor,file,{original:value});updateEditor();await refresh();
      $("editor-message").className="";$("editor-message").textContent="Saved. Source captured; handoff queued.";return true;
    }catch(error){$("editor-message").className="error";$("editor-message").textContent=error.message+" — your draft is still here.";return false;}
    finally{state.busy=false;$("editor-save").disabled=false;$("editor-text").disabled=false;$("editor-text").focus();}
  }
  async function closeEditor(force=false){
    if(state.busy)return false;
    if(state.editor&&$("editor-text").value!==state.editor.original&&!force&&!confirm("Discard unsaved changes?"))return false;
    state.editor=null;$("editor").hidden=true;$("vim-form").hidden=true;document.querySelector(".terminal-pane").classList.remove("editing");focusFiles();return true;
  }
  function formatList(list,long=false){return list.entries.map(e=>long?`${e.directory?"DIR ":e.kind.toUpperCase().padEnd(6)} ${String(e.bytes).padStart(7)}  ${e.name}${e.directory?"/":""}${e.archived?" [archived]":""}`:e.name+(e.directory?"/":"")+(e.archived?" [archived]":"")).join("\n")||(list.truncated?"More entries available in subdirectories":"(empty directory)");}
  async function run(line){
    if(!line.trim()||state.busy)return;if(!state.user){output("Open this page using scripts/open-terminal.ps1 to authenticate.","error");return;}
    if(state.confirm){const pending=state.confirm;state.confirm=null;if(line.trim().toLowerCase()!=="y"){output("Cancelled.","dim",line);return;}line=pending;}
    state.history.push(line);state.cursor=state.history.length;state.busy=true;prompt();$("command-input").value="";
    try{
      const [raw,...args]=split(line);const command=raw?.toLowerCase();
      const need=n=>{if(args.length<n)throw new Error(`Usage: ${manuals[command]?.split("\n")[0]||command}`);};
      if(command==="clear"){$("output").replaceChildren();document.querySelector(".welcome").hidden=true;}
      else if(command==="pwd")output(state.cwd,"",line);
      else if(command==="cd"){
        if(args.length>1)throw new Error("Quote a directory name containing spaces");const path=resolve(args[0]||"/");await navigate(path);output("","",line);
      }else if(command==="ls"){
        const paths=args.filter(a=>!a.startsWith("-"));if(paths.length>1)throw new Error("ls accepts one path");
        const list=await api("vault_list",{path:resolve(paths[0]||"."),archived:args.some(a=>a.includes("a")&&a.startsWith("-"))});output(formatList(list,args.some(a=>a.includes("l")&&a.startsWith("-"))),"",line);
      }else if(command==="tree"||command==="find"){
        const path=resolve(args[0]||".");const result=await api("vault_list",{path,recursive:true});
        const entries=command==="find"&&args[1]?result.entries.filter(e=>e.path.toLowerCase().includes(args[1].toLowerCase())):result.entries;
        output(entries.map(e=>command==="tree"?"  ".repeat(e.path.split("/").length-path.split("/").filter(Boolean).length-2)+(e.directory?"▸ ":"· ")+e.name:e.path).join("\n")||"(no entries)","",line);
      }else if(["cat","less"].includes(command)){need(1);await showFile(resolve(args[0]),line);}
      else if(["nano","vi","vim"].includes(command)){need(1);await openEditor(resolve(args[0]),command==="nano"?"nano":"vi");}
      else if(command==="mkdir"){const paths=args.filter(a=>a!=="-p");if(paths.length!==1)throw new Error(manuals.mkdir.split("\n")[0]);const r=await api("vault_mkdir",{path:resolve(paths[0])});output("Directory ready: "+r.path,"success",line);await refresh();}
      else if(command==="touch"){need(1);const file=await draft(resolve(args[0]));if(file.sha256!==null)output("Already exists; left unchanged.","dim",line);else{await saveFile(file,"",line);output("Created "+file.path,"success",line);await refresh();}}
      else if(command==="mv"||command==="cp"){need(2);const result=await api(command==="mv"?"vault_move":"vault_copy",{path:resolve(args[0]),destination:resolve(args[1])});output((command==="mv"?"Moved to ":"Copied to ")+result.path,"success",line);await refresh();}
      else if(command==="rm"){
        const paths=args.filter(a=>a!=="--yes");if(paths.length!==1)throw new Error(manuals.rm.split("\n")[0]);const path=resolve(paths[0]);
        if(!args.includes("--yes")){await read(path);state.confirm=`rm --yes ${JSON.stringify(path)}`;output("Archive "+path+"? Type y to confirm, anything else to cancel. History is retained.","",line);}
        else{const result=await api("vault_remove",{path});output("Archived. "+(result.archived?"Use ls -a to include it.":"Retained at "+result.path),"success",line);await refresh();}
      }else if(command==="rmdir"){need(1);await api("vault_rmdir",{path:resolve(args[0])});output("Empty folder removed.","success",line);await refresh();}
      else if(command==="grep"){
        const insensitive=args.includes("-i"),rest=args.filter(a=>a!=="-i");if(rest.length!==2)throw new Error(manuals.grep.split("\n")[0]);const file=await read(resolve(rest[1]));const matches=file.text.split("\n").map((s,i)=>({s,i})).filter(({s})=>(insensitive?s.toLowerCase():s).includes(insensitive?rest[0].toLowerCase():rest[0]));output(matches.map(({s,i})=>(i+1)+":"+s).join("\n")||"(no matching lines)","",line);
      }else if(command==="wc"){need(1);const file=await read(resolve(args[0]));output(`${file.text?file.text.split("\n").length:0} lines · ${file.text.trim()?file.text.trim().split(/\s+/).length:0} words · ${file.text.length} characters`,"",line);}
      else if(command==="stat"){need(1);const path=resolve(args[0]);const entry=state.entries.find(e=>e.path===path);if(entry?.directory){const result=await api("vault_list",{path});output(path+"\ndirectory · "+result.entries.length+" entries","",line);}else{const file=await read(path);output(`${file.path}\n${file.kind} · scope ${file.scope_id}\n${file.record_id||"ordinary Markdown"}\nrevision ${file.metadata.revision??"hash-checked"}\n${file.editable?"body editable":"read-only"}`,"",line);}}
      else if(command==="whoami")output(`${state.user.label}\nscopes: ${state.user.allowed_scopes.join(", ")}\n${state.user.can_write?"read/write":"read-only"}`,"",line);
      else if(command==="date")output(new Date().toLocaleString(undefined,{dateStyle:"full",timeStyle:"short"}),"",line);
      else if(command==="history")output(state.history.map((h,i)=>`${i+1}  ${h}`).join("\n"),"",line);
      else if(command==="refresh"){await refresh();output("Vault refreshed.","success",line);}
      else if(command==="man"||command==="help")output(args[0]?(manuals[args[0]]||"No manual page for "+args[0]):"GHOSTSHELL MEMORY TERMINAL\n\n"+commands.join("  ")+"\n\nTry man nano, man vi, man memory.\n"+manuals.help,"",line);
      else if(command==="exit"){await logout();}
      else throw new Error((command||"Command")+": command not found. Try man. This is a vault workspace, not a host shell.");
    }catch(error){output(error.message,"error",line);}
    finally{state.busy=false;prompt();if(!state.editor){if(state.confirm)startCommand("");else focusFiles();}scroll();}
  }
  async function logout(){if(state.editor&&!(await closeEditor()))return;await post("/v1/ui/logout",{});state.user=null;state.context=null;state.entries=[];state.history=[];state.cursor=0;state.areas={};state.confirm=null;$("editor-text").value="";$("editor-info").textContent="";$("editor-path").textContent="";$("command-input").value="";$("output").replaceChildren();$("file-tree").replaceChildren();$("profile-label").textContent="◈ locked";$("permission-label").textContent="";$("connection").textContent="● locked";$("connection").classList.remove("online");$("auth-message").hidden=false;$("auth-message").textContent="Session locked. Run open-terminal.ps1 to reconnect.";state.currentFiles=[];state.selected=null;$("files").replaceChildren();$("preview").textContent="Session locked.";$("preview-meta").textContent="";$("preview-edit").hidden=true;$("file-count").textContent="0";prompt();}
  $("prompt-form").addEventListener("submit",event=>{event.preventDefault();run($("command-input").value);});
  $("command-input").addEventListener("keydown",event=>{
    if(event.ctrlKey&&event.key.toLowerCase()==="c"){event.preventDefault();state.confirm=null;event.target.value="";output("^C","dim");return;}
    if(event.key==="ArrowUp"||event.key==="ArrowDown"){event.preventDefault();state.cursor=Math.max(0,Math.min(state.history.length,state.cursor+(event.key==="ArrowUp"?-1:1)));event.target.value=state.history[state.cursor]||"";}
    if(event.key==="Tab"){
      event.preventDefault();const value=event.target.value;const last=value.split(" ").pop();
      if(!value.includes(" ")){const matches=commands.filter(c=>c.startsWith(value));if(matches.length===1)event.target.value=matches[0]+" ";else if(matches.length)output(matches.join("  "),"dim");}
      else{const absolute=resolve(last||".");const matches=state.entries.filter(e=>e.path.startsWith(absolute));if(matches.length===1){const replacement=JSON.stringify(matches[0].path+(matches[0].directory?"/":""));event.target.value=value.slice(0,value.length-last.length)+replacement;}else if(matches.length)output(matches.slice(0,25).map(e=>e.path).join("\n"),"dim");}
    }
    if(event.ctrlKey&&event.key.toLowerCase()==="l"){event.preventDefault();run("clear");}
  });
  $("editor-text").setAttribute("wrap","off");$("editor-text").addEventListener("input",updateEditor);$("editor-text").addEventListener("scroll",()=>{$("line-numbers").scrollTop=$("editor-text").scrollTop;});
  $("editor-text").addEventListener("keydown",async event=>{
    const textarea=event.target,editor=state.editor;if(!editor)return;
    if((event.ctrlKey||event.metaKey)&&["s","o"].includes(event.key.toLowerCase())){event.preventDefault();await save();return;}
    if(event.ctrlKey&&event.key.toLowerCase()==="x"&&editor.mode==="nano"){event.preventDefault();await closeEditor();return;}
    if(editor.mode==="nano")return;
    if(event.key==="Escape"){event.preventDefault();state.vimMode="normal";state.pendingKey="";$("vim-form").hidden=true;updateEditor();return;}
    if(state.vimMode!=="normal"||event.ctrlKey||event.metaKey)return;
    const pos=textarea.selectionStart,text=textarea.value;
    const change=(value,start=pos)=>{textarea.value=value;textarea.setSelectionRange(start,start);updateEditor();};
    if(event.key===":"){event.preventDefault();$("vim-form").hidden=false;$("vim-command").value="";$("vim-command").focus();return;}
    if(["i","a","o"].includes(event.key)){event.preventDefault();if(event.key==="a")textarea.setSelectionRange(Math.min(text.length,pos+1),Math.min(text.length,pos+1));if(event.key==="o"){const end=text.indexOf("\n",pos);const at=end<0?text.length:end;change(text.slice(0,at)+"\n"+text.slice(at),at+1);}state.vimMode="insert";updateEditor();return;}
    event.preventDefault();let next=pos;
    if(event.key==="h")next=Math.max(0,pos-1);if(event.key==="l")next=Math.min(text.length,pos+1);
    const start=text.lastIndexOf("\n",pos-1)+1,end=text.indexOf("\n",pos),column=pos-start;
    if(event.key==="0")next=start;if(event.key==="$")next=end<0?text.length:end;
    if(["j","ArrowDown"].includes(event.key)&&end>=0){const nextEnd=text.indexOf("\n",end+1);next=Math.min(end+1+column,nextEnd<0?text.length:nextEnd);}
    if(["k","ArrowUp"].includes(event.key)&&start>0){const prevStart=text.lastIndexOf("\n",start-2)+1;next=Math.min(prevStart+column,start-1);}
    if(event.key==="ArrowLeft")next=Math.max(0,pos-1);if(event.key==="ArrowRight")next=Math.min(text.length,pos+1);
    if(event.key==="G")next=text.length;
    if(event.key==="g"&&state.pendingKey==="g")next=0;
    if(event.key==="x")change(text.slice(0,pos)+text.slice(pos+1));
    if(event.key==="d"&&state.pendingKey==="d"){change(text.slice(0,start)+text.slice(end<0?text.length:end+1),Math.min(start,text.length));state.pendingKey="";return;}
    state.pendingKey=["d","g"].includes(event.key)&&state.pendingKey!==event.key?event.key:"";textarea.setSelectionRange(next,next);
  });
  $("vim-form").addEventListener("submit",async event=>{
    event.preventDefault();const command=$("vim-command").value.trim();
    if(["w","wq","x"].includes(command)){if(await save()&&command!=="w")await closeEditor();}
    else if(command==="q!")await closeEditor(true);
    else if(command==="q"){if($("editor-text").value!==state.editor.original){$("editor-message").textContent="Unsaved changes. Use :w or :q!";return;}await closeEditor();}
    else $("editor-message").textContent="Supported: :w, :q, :q!, :wq, :x";
    $("vim-form").hidden=true;if(state.editor)$("editor-text").focus();
  });
  $("vim-command").addEventListener("keydown",event=>{if(event.key==="Escape"){event.preventDefault();$("vim-form").hidden=true;$("editor-text").focus();}});
  $("editor-save").addEventListener("click",save);$("editor-close").addEventListener("click",()=>closeEditor());
  $("help-button").addEventListener("click",()=>run("man"));$("logout").addEventListener("click",()=>logout().catch(error=>output(error.message,"error")));
  $("refresh-tree").addEventListener("click",()=>run("refresh"));$("root-button").addEventListener("click",()=>run("cd /"));$("toggle-tree").addEventListener("click",()=>$("sidebar").classList.toggle("mobile-open"));
  function safeAction(action){return ()=>Promise.resolve().then(action).catch(error=>output(error.message,"error"));}
  const actions={
    F1:()=>run("man"), F2:()=>run("cat /PROFILE.md"), F3:openSelection, F4:editSelection,
    F5:()=>state.selected&&!state.selected.directory&&startCommand("cp "+JSON.stringify(state.selected.path)+" "),
    F6:()=>state.selected&&startCommand("mv "+JSON.stringify(state.selected.path)+" "),
    F7:()=>startCommand("mkdir "), F8:()=>state.selected&&!state.selected.directory&&run("rm "+JSON.stringify(state.selected.path)),
    F9:()=>showLog($("transcript").hidden), F10:logout
  };
  for(const [id,fkey] of Object.entries({"profile-button":"F2","view-button":"F3","edit-button":"F4","copy-button":"F5","move-button":"F6","mkdir-button":"F7","archive-button":"F8","log-button":"F9","exit-button":"F10"}))$(id).addEventListener("click",safeAction(actions[fkey]));
  $("hide-log").addEventListener("click",()=>{showLog(false);focusFiles();});
  $("preview-edit").addEventListener("click",safeAction(editSelection));
  $("command-input").addEventListener("focus",()=>{$("ui-mode").textContent="COMMAND";});
  document.addEventListener("keydown",event=>{
    if(state.editor||!state.user)return;
    if(event.key==="Escape"){event.preventDefault();state.confirm=null;showLog(false);$("browser-panes").classList.remove("mobile-preview");focusFiles();return;}
    if(actions[event.key]){event.preventDefault();safeAction(actions[event.key])();return;}
    if(event.target.matches("input,textarea"))return;
    if(event.key===":"||event.key==="/"){event.preventDefault();startCommand(event.key==="/"?"find . ":"");return;}
    if(state.busy)return;
    if(["j","k","ArrowDown","ArrowUp"].includes(event.key)){
      event.preventDefault();const index=state.currentFiles.findIndex(e=>e.path===state.selected?.path);
      const direction=["j","ArrowDown"].includes(event.key)?1:-1;const next=state.currentFiles[Math.max(0,Math.min(state.currentFiles.length-1,index+direction))];
      if(next)selectEntry(next).then(()=>{const row=document.querySelector(".file-row.selected");row?.focus();row?.scrollIntoView({block:"nearest"});});
    }else if(["Enter","l","ArrowRight"].includes(event.key)){event.preventDefault();safeAction(openSelection)();}
    else if(["h","ArrowLeft","Backspace"].includes(event.key)){event.preventDefault();safeAction(()=>navigate(parent(state.cwd)))();}
    else if(event.key==="e"){event.preventDefault();safeAction(editSelection)();}
  });
  document.querySelectorAll("[data-run]").forEach(button=>button.addEventListener("click",()=>run(button.dataset.run)));
  window.addEventListener("beforeunload",event=>{if(state.editor&&$("editor-text").value!==state.editor.original){event.preventDefault();event.returnValue="";}});
  function clock(){$("clock").textContent=new Date().toLocaleTimeString(undefined,{hour:"2-digit",minute:"2-digit"});}clock();setInterval(clock,60000);
  async function boot(){
    try{
      const ticket=new URLSearchParams(location.hash.slice(1)).get("ticket");
      if(ticket){history.replaceState(null,"",location.pathname);await post("/v1/ui/login",{ticket});}
      state.user=await post("/v1/ui/session",{});
      state.context=(await api("open_context",{purpose:"Interactive vault terminal"})).context_id;
      await refresh();$("connection").textContent="● online";$("connection").classList.add("online");
      $("profile-label").textContent="◈ "+state.user.label;$("permission-label").textContent=state.user.can_write?"read / write":"read only";
      $("auth-message").textContent="Connected to your real vault · "+state.user.allowed_scopes.join(", ")+" · type man to explore";$("auth-message").hidden=true;prompt();focusFiles();
    }catch(error){state.user=null;$("auth-message").hidden=false;$("auth-message").classList.add("error");$("auth-message").textContent="Session locked. Open with: .\\scripts\\open-terminal.ps1 -RemoteHost ghostshell-memory";$("connection").textContent="● locked";$("preview").textContent="SSH session required.\n\nOpen this workspace with scripts/open-terminal.ps1.\nNo private vault data is loaded until you connect.";prompt();}
  }
  boot();
})();
