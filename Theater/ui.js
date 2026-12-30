'use strict';
const $=id=>document.getElementById(id);
const el=(tag,cls='',text='')=>{let n=document.createElement(tag);n.className=cls;n.textContent=text;return n};
const button=(cls,text,fn)=>{let b=el('button',cls,text);b.onclick=fn;return b};
const txt=s=>(s||'').replace(/<br\s*\/?>|\\n/gi,'\n').replace(/<[^>]+>/g,'').replace(/\{(?:playerName|userName)\}/gi,'指挥官');
const TOKEN=window.__TOKEN__||'';
const apiUrl=path=>path+(path.includes('?')?'&':'?')+'t='+encodeURIComponent(TOKEN);
const b64Bytes=s=>{const bin=atob(s),u=new Uint8Array(bin.length);for(let i=0;i<bin.length;i++)u[i]=bin.charCodeAt(i);return u};

let api,db,state,tab='cast',group='',filter='',query='',visible=[],pages=[],current,idx=0,prevIdx=-1,queue=[],timer,toastTimer,auto=false,rev=0,loading=false,scanning=false,panMode=false;
let images=new Map(),busy=0,pending=[],beatTimers=[],lineAutoToken=0,lineTypingDone=true,lineVoiceDone=true,lineVoicePlayed=false;
const headings={cast:'角色图鉴',mas:'主线章节',evs:'活动与支线',star:'我的收藏',recent:'最近播放'};
const groupOf=e=>db.groups.find(g=>g.id===e.group);
const title=e=>txt(e.title)+(e.num?' · '+(['','前篇','中篇','后篇'][e.num]||'第 '+e.num+' 段'):'');
const notify=s=>{clearTimeout(toastTimer);$('toast').textContent=s;$('toast').hidden=false;toastTimer=setTimeout(()=>$('toast').hidden=true,3600)};
const save=()=>api.save(++rev,state).catch(()=>notify('未能保存阅读进度'));

function clearBeatTimers(){beatTimers.forEach(clearTimeout);beatTimers=[]}

// ========================= Multi-Channel Web Audio Engine =========================
const AudioEngine=(()=>{
 let ctx=null,master=null,gVoice=null,gBgv=null,gBgvDuck=null,gBgm=null,gSe=null,analyser=null,timeBuf=null;
 let voiceSrc=null,voicePlaying=false,voiceToken=0,voiceOnEnd=null;
 let bgvSrc=null,bgvCue='',bgvToken=0;
 let bgmSrc=null,bgmCue='',bgmToken=0;
 const bufCache=new Map();

 function ensure(){
  if(!ctx){
   const AC=window.AudioContext||window.webkitAudioContext;
   ctx=new AC();
   master=ctx.createGain();master.connect(ctx.destination);
   gVoice=ctx.createGain();
   analyser=ctx.createAnalyser();analyser.fftSize=256;timeBuf=new Uint8Array(analyser.fftSize);
   gVoice.connect(analyser);analyser.connect(master);
   gBgvDuck=ctx.createGain();gBgv=ctx.createGain();gBgv.connect(gBgvDuck);gBgvDuck.connect(master);
   gBgm=ctx.createGain();gBgm.connect(master);
   gSe=ctx.createGain();gSe.connect(master);
   applyVolumes();
   if(api&&api.set_audio_muted)api.set_audio_muted(!!state?.muted).catch(()=>{});
  }
  if(ctx.state==='suspended')ctx.resume().catch(()=>{});
 }

 function applyVolumes(){
  if(!ctx||!state)return;
  const muted=!!state.muted,now=ctx.currentTime;
  master.gain.setTargetAtTime(muted?0:1,now,0.03);
  if(api&&api.set_audio_muted)api.set_audio_muted(muted).catch(()=>{});
  gVoice.gain.setTargetAtTime((state.volVoice??100)/100,now,0.03);
  gBgv.gain.setTargetAtTime((state.volBgv??55)/100,now,0.03);
  gBgm.gain.setTargetAtTime((state.volBgm??35)/100,now,0.05);
  gSe.gain.setTargetAtTime((state.volSe??65)/100,now,0.03);
 }

 async function loadBuf(kind,cue){
  const key=kind+':'+cue;
  if(bufCache.has(key))return bufCache.get(key);
  ensure();
  const job=(async()=>{
   try{
    const res=await fetch(apiUrl('/audio/'+kind+'/'+encodeURIComponent(cue)));
    if(!res.ok)return null;
    const arr=await res.arrayBuffer();
    return await ctx.decodeAudioData(arr);
   }catch{return null}
  })();
  bufCache.set(key,job);
  if(bufCache.size>48)bufCache.delete(bufCache.keys().next().value);
  return job;
 }

 function prefetchVoice(cue){if(cue)loadBuf('voice',cue)}

 function stopVoice(){
  voiceToken++;voiceOnEnd=null;
  if(voiceSrc){try{voiceSrc.onended=null;voiceSrc.stop()}catch{}voiceSrc=null}
  voicePlaying=false;
  if(ctx&&gBgvDuck)gBgvDuck.gain.setTargetAtTime(1.0,ctx.currentTime,0.12);
  $('replayVoice').classList.remove('speaking');
 }

 function onVoiceFinish(fn){
  if(!voicePlaying){if(fn)fn(false);return}
  voiceOnEnd=fn;
 }

 async function playVoice(cue,onEnd){
  stopVoice();
  if(!cue){if(onEnd)onEnd(false);return}
  const tok=voiceToken;voiceOnEnd=onEnd||null;
  const buf=await loadBuf('voice',cue);
  if(tok!==voiceToken||!buf){if(tok===voiceToken&&voiceOnEnd){const cb=voiceOnEnd;voiceOnEnd=null;cb(false)}return}
  ensure();
  const src=ctx.createBufferSource();
  src.buffer=buf;src.connect(gVoice);
  voiceSrc=src;voicePlaying=true;
  gBgvDuck.gain.setTargetAtTime(0.45,ctx.currentTime,0.08);
  $('replayVoice').classList.add('speaking');
  src.onended=()=>{
   if(tok!==voiceToken)return;
   voiceSrc=null;voicePlaying=false;
   gBgvDuck.gain.setTargetAtTime(1.0,ctx.currentTime,0.18);
   $('replayVoice').classList.remove('speaking');
   if(voiceOnEnd){const cb=voiceOnEnd;voiceOnEnd=null;cb(true)}
  };
  src.start();
 }

 async function setBgv(cue){
  cue=cue||'';
  if(cue===bgvCue)return;
  bgvCue=cue;const tok=++bgvToken;
  if(bgvSrc){try{bgvSrc.stop()}catch{}bgvSrc=null}
  if(!cue)return;
  const buf=await loadBuf('bgv',cue);
  if(tok!==bgvToken||!buf)return;
  ensure();
  const src=ctx.createBufferSource();
  src.buffer=buf;src.loop=true;src.connect(gBgv);
  bgvSrc=src;src.start();
 }

 async function setBgm(cue){
  cue=cue||'';
  if(cue===bgmCue)return;
  bgmCue=cue;const tok=++bgmToken;
  if(bgmSrc){
   const old=bgmSrc;bgmSrc=null;
   try{old.stop()}catch{}
  }
  if(!cue)return;
  const buf=await loadBuf('bgm',cue);
  if(tok!==bgmToken||!buf)return;
  ensure();
  const src=ctx.createBufferSource();
  src.buffer=buf;src.loop=true;src.connect(gBgm);
  bgmSrc=src;src.start();
 }

 async function playSe(cue,vol=1.0){
  if(!cue)return;
  const buf=await loadBuf('se',cue);
  if(!buf||!ctx)return;
  ensure();
  const src=ctx.createBufferSource();
  const g=ctx.createGain();g.gain.value=Math.max(0,Math.min(1.5,vol));
  src.buffer=buf;src.connect(g);g.connect(gSe);
  src.start();
 }

 function stopAll(){
  stopVoice();setBgv('');setBgm('');
 }

 function mouthLevel(){
  if(!voicePlaying||!analyser||!timeBuf)return 0;
  analyser.getByteTimeDomainData(timeBuf);
  let sum=0;
  for(let i=0;i<timeBuf.length;i++){const d=(timeBuf[i]-128)/128;sum+=d*d}
  const rms=Math.sqrt(sum/timeBuf.length);
  return Math.min(1.0,Math.max(0.0,(rms-0.015)*5.5));
 }

 return {ensure,applyVolumes,playVoice,stopVoice,onVoiceFinish,prefetchVoice,setBgv,setBgm,playSe,stopAll,mouthLevel,isVoicePlaying:()=>voicePlaying};
})();

// ========================= WebGL2 Linear HDR Live2D + Unity URP Post-Process Renderer =========================
const Live2DStage=(()=>{
 const canvas=$('l2d');
 let gl=null,isGL2=false,hdrExt=null;
 let progDraw=null,progMask=null,progMosaic=null,progBlit=null,progPrefilter=null,progBlur=null,progUpsample=null,progComp=null;
 let modelId='',layout=null,textures=[],vboPos=null,vboUv=null,ibo=null,vboQuad=null;
 let vOffsets=[],iOffsets=[],drawCount=0;
 let maskFbo=null,maskTex=null,sceneFbo=null,sceneTex=null,grabTex=null,fboW=0,fboH=0;
 const MIPS=5;
 let mipA=[],mipB=[],mipW=[],mipH=[];
 let running=false,rafId=0,lastTs=0,stepping=false,triggerQueue=[];
 let latestFrame=null,zoom=1.0,panX=0.0,panY=0.0;

 const VS_MESH=`attribute vec2 a_pos;attribute vec2 a_uv;uniform vec2 u_scale;uniform vec2 u_offset;varying vec2 v_uv;void main(){v_uv=a_uv;gl_Position=vec4(a_pos*u_scale+u_offset,0.0,1.0);}`;
 const FS_DRAW=`precision highp float;uniform sampler2D u_tex;uniform sampler2D u_mask;uniform float u_opacity;uniform float u_useMask;uniform float u_invertMask;uniform float u_linear;uniform vec2 u_vp;varying vec2 v_uv;void main(){vec4 c=texture2D(u_tex,v_uv);vec3 rgb=u_linear>0.5?pow(max(c.rgb,vec3(0.0)),vec3(2.2)):c.rgb;float a=c.a*u_opacity;if(u_useMask>0.5){float m=texture2D(u_mask,gl_FragCoord.xy/u_vp).a;a*=u_invertMask>0.5?(1.0-m):m;}gl_FragColor=vec4(rgb*a,a);}`;
 const FS_MASK=`precision mediump float;uniform sampler2D u_tex;varying vec2 v_uv;void main(){float a=texture2D(u_tex,v_uv).a;gl_FragColor=vec4(1.0,1.0,1.0,a);}`;
 const FS_MOSAIC=`precision highp float;uniform sampler2D u_tex;uniform sampler2D u_grab;uniform sampler2D u_mask;uniform float u_opacity;uniform float u_useMask;uniform float u_invertMask;uniform vec2 u_vp;uniform float u_block;varying vec2 v_uv;void main(){float a=texture2D(u_tex,v_uv).a*u_opacity;if(u_useMask>0.5){float m=texture2D(u_mask,gl_FragCoord.xy/u_vp).a;a*=u_invertMask>0.5?(1.0-m):m;}if(a<0.01)discard;vec2 cell=(floor(gl_FragCoord.xy/u_block)+0.5)*u_block/u_vp;vec4 bg=texture2D(u_grab,clamp(cell,vec2(0.001),vec2(0.999)));gl_FragColor=vec4(bg.rgb*a,a);}`;
 const VS_QUAD=`attribute vec2 a_pos;varying vec2 v_uv;void main(){v_uv=a_pos*0.5+0.5;gl_Position=vec4(a_pos,0.0,1.0);}`;
 const FS_BLIT=`precision highp float;uniform sampler2D u_tex;uniform float u_linear;varying vec2 v_uv;void main(){vec4 c=texture2D(u_tex,v_uv);vec3 rgb=u_linear>0.5?pow(clamp(c.rgb,0.0,1.0),vec3(1.0/2.2)):c.rgb;gl_FragColor=vec4(rgb,c.a);}`;
 // Exact Unity URP Bloom Prefilter (Linear space soft knee tuned to match URP HDR highlight bloom)
 const FS_PREFILTER=`precision highp float;uniform sampler2D u_tex;uniform float u_thresh;varying vec2 v_uv;void main(){vec3 c=max(texture2D(u_tex,v_uv).rgb,vec3(0.0));float br=max(c.r,max(c.g,c.b));float th=u_thresh*0.48;float knee=th*0.65;float rq=clamp(br-(th-knee),0.0,2.0*knee);rq=(rq*rq)/(4.0*knee+0.0001);float mult=max(rq,br-th)/max(br,0.0001);gl_FragColor=vec4(c*mult,1.0);}`;
 // 9-tap separable Gaussian blur (Unity URP Bloom H/V passes)
 const FS_BLUR=`precision highp float;uniform sampler2D u_tex;uniform vec2 u_dir;varying vec2 v_uv;void main(){vec3 s=texture2D(u_tex,v_uv).rgb*0.22702703;s+=texture2D(u_tex,v_uv+u_dir*1.38461538).rgb*0.31621622;s+=texture2D(u_tex,v_uv-u_dir*1.38461538).rgb*0.31621622;s+=texture2D(u_tex,v_uv+u_dir*3.23076923).rgb*0.07027027;s+=texture2D(u_tex,v_uv-u_dir*3.23076923).rgb*0.07027027;gl_FragColor=vec4(s,1.0);}`;
 // Progressive mip upsample accumulating tight + wide halo energy with URP scatter
 const FS_UPSAMPLE=`precision highp float;uniform sampler2D u_high;uniform sampler2D u_low;uniform float u_scatter;varying vec2 v_uv;void main(){vec3 hi=texture2D(u_high,v_uv).rgb;vec3 lo=texture2D(u_low,v_uv).rgb;gl_FragColor=vec4(hi*0.52+lo*u_scatter,1.0);}`;
 // Final Unity URP UberPost Composite: Edge-safe Linear CA + Pure Linear Tinted Bloom + Warm Line Halo + Linear->sRGB
 const FS_COMP=`precision highp float;uniform sampler2D u_scene;uniform sampler2D u_tight;uniform sampler2D u_bloom;uniform vec3 u_tintLin;uniform float u_gain;uniform float u_ca;uniform float u_blurEdge;varying vec2 v_uv;void main(){vec2 d=v_uv-0.5;float r2=dot(d,d);float r=sqrt(r2);float eFade=smoothstep(0.0,0.025,min(min(v_uv.x,1.0-v_uv.x),min(v_uv.y,1.0-v_uv.y)));vec2 caOff=d*r2*u_ca*0.24*eFade;vec4 baseG=texture2D(u_scene,v_uv);float cR=texture2D(u_scene,clamp(v_uv+caOff,vec2(0.002),vec2(0.998))).r;float cB=texture2D(u_scene,clamp(v_uv-caOff,vec2(0.002),vec2(0.998))).b;vec3 col=baseG.a>0.01?vec3(cR,baseG.g,cB):baseG.rgb;vec3 tight=texture2D(u_tight,v_uv).rgb;vec3 wide=texture2D(u_bloom,v_uv).rgb;vec3 coreTint=mix(vec3(1.0),u_tintLin,0.72);vec3 haloTint=mix(vec3(1.0),u_tintLin,0.96);vec3 bloom=tight*coreTint*(u_gain*0.48)+wide*haloTint*(u_gain*0.92);col+=bloom;float edge=smoothstep(0.38,0.82,r);col+=wide*haloTint*(edge*u_blurEdge*0.18);vec3 srgb=pow(clamp(col,0.0,1.0),vec3(1.0/2.2));gl_FragColor=vec4(srgb,1.0);}`;

 function compile(type,src){
  const s=gl.createShader(type);gl.shaderSource(s,src);gl.compileShader(s);
  if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw Error(gl.getShaderInfoLog(s));
  return s;
 }
 function program(vs,fs){
  const p=gl.createProgram();gl.attachShader(p,compile(gl.VERTEX_SHADER,vs));gl.attachShader(p,compile(gl.FRAGMENT_SHADER,fs));gl.linkProgram(p);
  if(!gl.getProgramParameter(p,gl.LINK_STATUS))throw Error(gl.getProgramInfoLog(p));
  return p;
 }
 function makeTex(w,h,linear=true,hdr=false){
  const t=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,t);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,linear?gl.LINEAR:gl.NEAREST);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,linear?gl.LINEAR:gl.NEAREST);
  if(w&&h){
   if(hdr&&isGL2&&hdrExt)gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA16F,w,h,0,gl.RGBA,gl.HALF_FLOAT,null);
   else gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,w,h,0,gl.RGBA,gl.UNSIGNED_BYTE,null);
  }
  return t;
 }
 function initGL(){
  if(gl)return;
  const opts={alpha:true,premultipliedAlpha:true,antialias:true,preserveDrawingBuffer:true};
  gl=canvas.getContext('webgl2',opts);
  if(gl){
   isGL2=true;
   hdrExt=gl.getExtension('EXT_color_buffer_float')||gl.getExtension('EXT_color_buffer_half_float');
  }else{
   gl=canvas.getContext('webgl',opts);
   isGL2=false;
  }
  if(!gl)throw Error('WebGL unavailable');
  progDraw=program(VS_MESH,FS_DRAW);
  progMask=program(VS_MESH,FS_MASK);
  progMosaic=program(VS_MESH,FS_MOSAIC);
  progBlit=program(VS_QUAD,FS_BLIT);
  progPrefilter=program(VS_QUAD,FS_PREFILTER);
  progBlur=program(VS_QUAD,FS_BLUR);
  progUpsample=program(VS_QUAD,FS_UPSAMPLE);
  progComp=program(VS_QUAD,FS_COMP);
  vboPos=gl.createBuffer();vboUv=gl.createBuffer();ibo=gl.createBuffer();
  vboQuad=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,vboQuad);
  gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
  maskFbo=gl.createFramebuffer();sceneFbo=gl.createFramebuffer();
  mipA=[];mipB=[];
  for(let m=0;m<MIPS;m++){
   mipA.push({fbo:gl.createFramebuffer(),tex:null});
   mipB.push({fbo:gl.createFramebuffer(),tex:null});
  }
 }
 function ensureSize(){
  const dpr=Math.min(window.devicePixelRatio||1,2);
  const w=Math.max(2,Math.round(canvas.clientWidth*dpr));
  const h=Math.max(2,Math.round(canvas.clientHeight*dpr));
  if(w===fboW&&h===fboH)return;
  fboW=w;fboH=h;canvas.width=w;canvas.height=h;
  for(const t of [maskTex,sceneTex,grabTex])if(t)gl.deleteTexture(t);
  const useHdr=!!(isGL2&&hdrExt);
  maskTex=makeTex(w,h,true,false);
  sceneTex=makeTex(w,h,true,useHdr);
  grabTex=makeTex(w,h,false,useHdr);
  const attach=(fbo,tex)=>{gl.bindFramebuffer(gl.FRAMEBUFFER,fbo);gl.framebufferTexture2D(gl.FRAMEBUFFER,gl.COLOR_ATTACHMENT0,gl.TEXTURE_2D,tex,0)};
  attach(maskFbo,maskTex);attach(sceneFbo,sceneTex);
  mipW=[];mipH=[];
  let mw=Math.max(2,w>>1),mh=Math.max(2,h>>1);
  for(let m=0;m<MIPS;m++){
   if(mipA[m].tex)gl.deleteTexture(mipA[m].tex);
   if(mipB[m].tex)gl.deleteTexture(mipB[m].tex);
   mipA[m].tex=makeTex(mw,mh,true,useHdr);
   mipB[m].tex=makeTex(mw,mh,true,useHdr);
   attach(mipA[m].fbo,mipA[m].tex);
   attach(mipB[m].fbo,mipB[m].tex);
   mipW.push(mw);mipH.push(mh);
   mw=Math.max(2,mw>>1);mh=Math.max(2,mh>>1);
  }
  gl.bindFramebuffer(gl.FRAMEBUFFER,null);
 }

 async function loadTexture(id,idx){
  const img=new Image();
  img.src=apiUrl('/l2d/tex/'+encodeURIComponent(id)+'/'+idx);
  await img.decode();
  gl.activeTexture(gl.TEXTURE0);
  const t=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,t);
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR_MIPMAP_LINEAR);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
  gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,img);
  gl.generateMipmap(gl.TEXTURE_2D);
  return t;
 }

 function parseFrame(buf){
  const dv=new DataView(buf);
  const n=dv.getUint32(0,true);
  const alphas=new Float32Array(buf,4,n);
  const orders=new Int32Array(buf,4+n*4,n);
  const verts=new Float32Array(buf,4+n*8);
  return {n,alphas,orders,verts};
 }

 function renderFrame(frame){
  if(!gl||!layout||!frame)return;
  ensureSize();
  const {n,alphas,orders,verts}=frame;
  const useAtmo=state?.atmosphere!==false;
  const useLinear=useAtmo?1.0:0.0;
  gl.disable(gl.CULL_FACE);gl.disable(gl.DEPTH_TEST);gl.enable(gl.BLEND);
  gl.bindBuffer(gl.ARRAY_BUFFER,vboPos);gl.bufferData(gl.ARRAY_BUFFER,verts,gl.DYNAMIC_DRAW);

  const [cw,ch,ox,oy,ppu]=layout.canvas;
  const modelH=ch/ppu,modelW=cw/ppu;
  const viewAspect=fboW/fboH,modelAspect=modelW/modelH;
  let scaleY=2.0/modelH,scaleX=scaleY/viewAspect;
  if(viewAspect>modelAspect){const cover=Math.min(viewAspect/modelAspect,1.42);scaleX*=cover;scaleY*=cover}
  else{scaleX=2.0/modelW;scaleY=scaleX*viewAspect}
  scaleX*=zoom;scaleY*=zoom;
  const offX=panX,offY=panY;

  const sorted=new Array(n);
  for(let i=0;i<n;i++)sorted[i]=i;
  sorted.sort((a,b)=>orders[a]-orders[b]||a-b);

  gl.bindFramebuffer(gl.FRAMEBUFFER,sceneFbo);
  gl.viewport(0,0,fboW,fboH);
  gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);

  let lastMaskKey='';
  const bindMesh=(prog,drawIdx)=>{
   const locPos=gl.getAttribLocation(prog,'a_pos');
   const locUv=gl.getAttribLocation(prog,'a_uv');
   const byteOff=vOffsets[drawIdx]*8;
   gl.bindBuffer(gl.ARRAY_BUFFER,vboPos);gl.enableVertexAttribArray(locPos);gl.vertexAttribPointer(locPos,2,gl.FLOAT,false,0,byteOff);
   gl.bindBuffer(gl.ARRAY_BUFFER,vboUv);gl.enableVertexAttribArray(locUv);gl.vertexAttribPointer(locUv,2,gl.FLOAT,false,0,byteOff);
   gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,ibo);
   gl.uniform2f(gl.getUniformLocation(prog,'u_scale'),scaleX,scaleY);
   gl.uniform2f(gl.getUniformLocation(prog,'u_offset'),offX,offY);
  };

  for(let s=0;s<n;s++){
   const i=sorted[s];
   const op=alphas[i];
   const ic=layout.ic[i];
   if(op<=0.001||!ic)continue;
   const tex=textures[layout.tex[i]];
   if(!tex)continue;
   const masks=layout.masks[i];
   const hasMask=masks&&masks.length>0;

   if(hasMask){
    const mkey=masks.join(',');
    if(mkey!==lastMaskKey){
     lastMaskKey=mkey;
     gl.bindFramebuffer(gl.FRAMEBUFFER,maskFbo);
     gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);
     gl.useProgram(progMask);
     gl.blendFuncSeparate(gl.ONE,gl.ONE_MINUS_SRC_ALPHA,gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
     gl.activeTexture(gl.TEXTURE0);
     gl.uniform1i(gl.getUniformLocation(progMask,'u_tex'),0);
     for(let mi=0;mi<masks.length;mi++){
      const mIdx=masks[mi],mic=layout.ic[mIdx],mtex=textures[layout.tex[mIdx]];
      if(!mic||!mtex)continue;
      bindMesh(progMask,mIdx);
      gl.bindTexture(gl.TEXTURE_2D,mtex);
      gl.drawElements(gl.TRIANGLES,mic,gl.UNSIGNED_SHORT,iOffsets[mIdx]*2);
     }
     gl.bindFramebuffer(gl.FRAMEBUFFER,sceneFbo);
    }
   }

   const flags=layout.flags[i];
   const isMosaic=layout.mosaic&&layout.mosaic[i]>0;
   if(isMosaic&&!state?.dynamicMosaic)continue;

   if(isMosaic){
    gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,grabTex);
    gl.copyTexSubImage2D(gl.TEXTURE_2D,0,0,0,0,0,fboW,fboH);
    gl.useProgram(progMosaic);bindMesh(progMosaic,i);
    gl.blendFuncSeparate(gl.ONE,gl.ONE_MINUS_SRC_ALPHA,gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
    gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,tex);
    gl.uniform1i(gl.getUniformLocation(progMosaic,'u_tex'),0);
    gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,maskTex);
    gl.uniform1i(gl.getUniformLocation(progMosaic,'u_mask'),1);
    gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,grabTex);
    gl.uniform1i(gl.getUniformLocation(progMosaic,'u_grab'),2);
    gl.uniform1f(gl.getUniformLocation(progMosaic,'u_opacity'),op);
    gl.uniform1f(gl.getUniformLocation(progMosaic,'u_useMask'),hasMask?1.0:0.0);
    gl.uniform1f(gl.getUniformLocation(progMosaic,'u_invertMask'),(flags&8)?1.0:0.0);
    gl.uniform2f(gl.getUniformLocation(progMosaic,'u_vp'),fboW,fboH);
    gl.uniform1f(gl.getUniformLocation(progMosaic,'u_block'),Math.max(10.0,fboH/58.0));
    gl.drawElements(gl.TRIANGLES,ic,gl.UNSIGNED_SHORT,iOffsets[i]*2);
   }else{
    gl.useProgram(progDraw);bindMesh(progDraw,i);
    if(flags&1)gl.blendFuncSeparate(gl.ONE,gl.ONE,gl.ZERO,gl.ONE);
    else if(flags&2)gl.blendFuncSeparate(gl.DST_COLOR,gl.ONE_MINUS_SRC_ALPHA,gl.ZERO,gl.ONE);
    else gl.blendFuncSeparate(gl.ONE,gl.ONE_MINUS_SRC_ALPHA,gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
    gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,tex);
    gl.uniform1i(gl.getUniformLocation(progDraw,'u_tex'),0);
    gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,maskTex);
    gl.uniform1i(gl.getUniformLocation(progDraw,'u_mask'),1);
    gl.uniform1f(gl.getUniformLocation(progDraw,'u_opacity'),op);
    gl.uniform1f(gl.getUniformLocation(progDraw,'u_useMask'),hasMask?1.0:0.0);
    gl.uniform1f(gl.getUniformLocation(progDraw,'u_invertMask'),(flags&8)?1.0:0.0);
    gl.uniform1f(gl.getUniformLocation(progDraw,'u_linear'),useLinear);
    gl.uniform2f(gl.getUniformLocation(progDraw,'u_vp'),fboW,fboH);
    gl.drawElements(gl.TRIANGLES,ic,gl.UNSIGNED_SHORT,iOffsets[i]*2);
   }
  }

  // Unity URP 5-Level Mip-Pyramid Linear Bloom + ChromaticAberration + BlurCircle
  const drawQuad=(prog)=>{
   const locQ=gl.getAttribLocation(prog,'a_pos');
   gl.bindBuffer(gl.ARRAY_BUFFER,vboQuad);gl.enableVertexAttribArray(locQ);gl.vertexAttribPointer(locQ,2,gl.FLOAT,false,0,0);
   gl.drawArrays(gl.TRIANGLE_STRIP,0,4);
  };
  const pp=layout.pp;
  if(useAtmo&&pp&&pp.bloom){
   gl.disable(gl.BLEND);
   const tint=pp.bloom.tint||[1.0,0.85,0.75];
   // Convert sRGB tint to Linear light — preserves deep rose/amber saturation when blooming over dark lines!
   const tintLin=[Math.pow(Math.max(0,tint[0]),2.2),Math.pow(Math.max(0,tint[1]),2.2),Math.pow(Math.max(0,tint[2]),2.2)];
   const intensity=Math.max(0,pp.bloom.intensity||0)*(pp.weight??1.0);
   const scatter=Math.min(0.92,Math.max(0.35,pp.bloom.scatter??0.7));
   const thresh=Math.min(1.1,Math.max(0.4,pp.bloom.threshold??1.0));
   const caAmt=Math.min(0.12,Math.max(0,pp.ca||0));
   const blurEdge=pp.blurCircle?Math.min(0.35,Math.max(0.06,(pp.blurCircle.blur||0.5)*0.22)):0.10;

   // 1) Prefilter into mip0 (1/2 res) using exact URP Linear soft-knee
   gl.bindFramebuffer(gl.FRAMEBUFFER,mipA[0].fbo);gl.viewport(0,0,mipW[0],mipH[0]);
   gl.useProgram(progPrefilter);
   gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,sceneTex);
   gl.uniform1i(gl.getUniformLocation(progPrefilter,'u_tex'),0);
   gl.uniform1f(gl.getUniformLocation(progPrefilter,'u_thresh'),thresh);
   drawQuad(progPrefilter);

   // 2) Downsample pyramid (5 levels: 1/2 -> 1/4 -> 1/8 -> 1/16 -> 1/32) with separable H/V Gaussian blur
   gl.useProgram(progBlur);
   gl.uniform1i(gl.getUniformLocation(progBlur,'u_tex'),0);
   for(let m=0;m<MIPS;m++){
    const srcTex=m===0?mipA[0].tex:mipA[m-1].tex;
    const w=mipW[m],h=mipH[m];
    gl.viewport(0,0,w,h);
    gl.bindFramebuffer(gl.FRAMEBUFFER,mipB[m].fbo);
    gl.bindTexture(gl.TEXTURE_2D,srcTex);
    gl.uniform2f(gl.getUniformLocation(progBlur,'u_dir'),1.4/w,0.0);
    drawQuad(progBlur);
    gl.bindFramebuffer(gl.FRAMEBUFFER,mipA[m].fbo);
    gl.bindTexture(gl.TEXTURE_2D,mipB[m].tex);
    gl.uniform2f(gl.getUniformLocation(progBlur,'u_dir'),0.0,1.4/h);
    drawQuad(progBlur);
   }

   // 3) Progressive upsample pyramid (mip4 -> mip3 -> mip2 -> mip1 -> mip0) with exact URP scatter
   gl.useProgram(progUpsample);
   gl.uniform1i(gl.getUniformLocation(progUpsample,'u_high'),0);
   gl.uniform1i(gl.getUniformLocation(progUpsample,'u_low'),1);
   gl.uniform1f(gl.getUniformLocation(progUpsample,'u_scatter'),scatter);
   let lowTex=mipA[MIPS-1].tex;
   for(let m=MIPS-2;m>=0;m--){
    gl.bindFramebuffer(gl.FRAMEBUFFER,mipB[m].fbo);
    gl.viewport(0,0,mipW[m],mipH[m]);
    gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,mipA[m].tex);
    gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,lowTex);
    drawQuad(progUpsample);
    lowTex=mipB[m].tex;
   }

   // 4) Final Linear -> sRGB Composite
   const gain=intensity>0.01?Math.min(1.35,0.34*(1.0+Math.log1p(intensity))):0.0;
   gl.bindFramebuffer(gl.FRAMEBUFFER,null);gl.viewport(0,0,fboW,fboH);
   gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);
   gl.useProgram(progComp);
   gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,sceneTex);
   gl.uniform1i(gl.getUniformLocation(progComp,'u_scene'),0);
   gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,mipA[0].tex);
   gl.uniform1i(gl.getUniformLocation(progComp,'u_tight'),1);
   gl.activeTexture(gl.TEXTURE2);gl.bindTexture(gl.TEXTURE_2D,lowTex);
   gl.uniform1i(gl.getUniformLocation(progComp,'u_bloom'),2);
   gl.uniform3f(gl.getUniformLocation(progComp,'u_tintLin'),tintLin[0],tintLin[1],tintLin[2]);
   gl.uniform1f(gl.getUniformLocation(progComp,'u_gain'),gain);
   gl.uniform1f(gl.getUniformLocation(progComp,'u_ca'),caAmt);
   gl.uniform1f(gl.getUniformLocation(progComp,'u_blurEdge'),blurEdge);
   drawQuad(progComp);
  }else{
   gl.bindFramebuffer(gl.FRAMEBUFFER,null);
   gl.viewport(0,0,fboW,fboH);
   gl.clearColor(0,0,0,0);gl.clear(gl.COLOR_BUFFER_BIT);
   gl.useProgram(progBlit);
   gl.blendFunc(gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
   gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,sceneTex);
   gl.uniform1i(gl.getUniformLocation(progBlit,'u_tex'),0);
   gl.uniform1f(gl.getUniformLocation(progBlit,'u_linear'),useLinear);
   drawQuad(progBlit);
  }
 }

 async function loop(ts){
  if(!running)return;
  rafId=requestAnimationFrame(loop);
  if(stepping||!modelId)return;
  const dt=lastTs?Math.min(0.08,Math.max(0.001,(ts-lastTs)/1000)):0.016;
  lastTs=ts;
  stepping=true;
  const id=modelId;
  const trigs=triggerQueue.splice(0);
  const mouth=AudioEngine.mouthLevel();
  try{
   const res=await fetch(apiUrl('/l2d/step/'+encodeURIComponent(id)),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({dt,mouth,triggers:trigs})
   });
   if(res.ok&&running&&id===modelId){
    const seHdr=res.headers.get('X-SE');
    if(seHdr){
     try{for(const [cue,vol] of JSON.parse(seHdr))AudioEngine.playSe(cue,vol)}catch{}
    }
    latestFrame=parseFrame(await res.arrayBuffer());
    renderFrame(latestFrame);
   }
  }catch{}finally{stepping=false}
 }

 async function open(id){
  if(id===modelId&&layout){canvas.hidden=false;if(!running){running=true;lastTs=0;rafId=requestAnimationFrame(loop)}return true}
  close();
  try{
   initGL();
   const res=await fetch(apiUrl('/l2d/open/'+encodeURIComponent(id)));
   if(!res.ok)return false;
   const data=await res.json();
   const texs=await Promise.all(Array.from({length:data.texCount},(_,i)=>loadTexture(id,i)));
   // Prepare UV and index buffers (per-drawable vertex byte offsets avoid Uint16 overflow)
   const uvBytes=b64Bytes(data.uv);
   const idxBytes=b64Bytes(data.indices);
   vOffsets=[];iOffsets=[];
   let vo=0,io=0;
   drawCount=data.vc.length;
   for(let i=0;i<drawCount;i++){
    vOffsets.push(vo);iOffsets.push(io);
    vo+=data.vc[i];io+=data.ic[i];
   }
   // Recreate vertex/UV/index buffers per model to avoid ANGLE D3D11 static buffer stale-cache bugs when switching models
   if(vboPos)gl.deleteBuffer(vboPos);
   if(vboUv)gl.deleteBuffer(vboUv);
   if(ibo)gl.deleteBuffer(ibo);
   vboPos=gl.createBuffer();vboUv=gl.createBuffer();ibo=gl.createBuffer();
   gl.bindBuffer(gl.ARRAY_BUFFER,vboUv);gl.bufferData(gl.ARRAY_BUFFER,uvBytes,gl.STATIC_DRAW);
   gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,ibo);gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,idxBytes,gl.STATIC_DRAW);
   layout=data;textures=texs;modelId=id;triggerQueue=[];latestFrame=null;panX=0.0;panY=0.0;
   canvas.hidden=false;running=true;lastTs=0;
   rafId=requestAnimationFrame(loop);
   return true;
  }catch(err){console.error('Live2D open failed',err);close();return false}
 }

 async function resetTo(scene,motions,preferLoop){
  if(!modelId)return;
  triggerQueue=[];
  stepping=true;
  const id=modelId;
  try{
   const res=await fetch(apiUrl('/l2d/reset/'+encodeURIComponent(id)),{
    method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({scene,motions,preferLoop})
   });
   if(res.ok&&id===modelId){
    latestFrame=parseFrame(await res.arrayBuffer());
    renderFrame(latestFrame);
   }
  }catch{}finally{stepping=false}
 }

 function trigger(name){if(modelId&&name)triggerQueue.push(name)}

 function close(){
  running=false;if(rafId){cancelAnimationFrame(rafId);rafId=0}
  if(gl){
   if(textures.length){textures.forEach(t=>gl.deleteTexture(t));textures=[]}
   if(vboPos){gl.deleteBuffer(vboPos);vboPos=null}
   if(vboUv){gl.deleteBuffer(vboUv);vboUv=null}
   if(ibo){gl.deleteBuffer(ibo);ibo=null}
  }
  modelId='';layout=null;latestFrame=null;triggerQueue=[];
  canvas.hidden=true;
 }

 function setZoom(z){zoom=Math.max(0.4,Math.min(3.0,z));if(latestFrame)renderFrame(latestFrame);return zoom}
 function getZoom(){return zoom}
 function setPan(x,y){panX=Math.max(-2.0,Math.min(2.0,x));panY=Math.max(-2.0,Math.min(2.0,y));if(latestFrame)renderFrame(latestFrame);return {x:panX,y:panY}}
 function panByPixels(dx,dy){
  const w=canvas.clientWidth||1280,h=canvas.clientHeight||720;
  return setPan(panX+(dx*2)/w,panY-(dy*2)/h);
 }
 function getPan(){return {x:panX,y:panY}}
 function resetView(){zoom=1.0;panX=0.0;panY=0.0;if(latestFrame)renderFrame(latestFrame);return {zoom,x:0,y:0}}

 return {open,resetTo,trigger,close,setZoom,getZoom,setPan,panByPixels,getPan,resetView,activeId:()=>modelId};
})();

// ========================= 2D Atmospheric FX & Particle Renderer =========================
const FxLayer=(()=>{
 const canvas=$('fxCanvas'),veil=$('fxVeil'),lines=$('fxLines');
 let ctx=null,mode='',raf=0,parts=[],lastT=0;

 function spawn(kind,w,h){
  parts=[];
  const count=kind==='snow'?65:kind==='teleport'?40:34;
  for(let i=0;i<count;i++){
   parts.push({
    x:Math.random()*w,y:Math.random()*h,
    r:kind==='snow'?2+Math.random()*4.5:kind==='teleport'?1.5+Math.random()*3:14+Math.random()*34,
    vx:kind==='snow'?(Math.random()-.35)*38:kind==='teleport'?(Math.random()-.5)*12:(Math.random()-.5)*14,
    vy:kind==='snow'?48+Math.random()*65:kind==='teleport'?-(90+Math.random()*130):-(10+Math.random()*18),
    ph:Math.random()*Math.PI*2,
    hue:kind==='romance'?(Math.random()<.55?'255,215,155':'255,175,205'):'180,225,255',
   });
  }
 }

 function tick(ts){
  if(!mode)return;
  raf=requestAnimationFrame(tick);
  const w=canvas.clientWidth||1280,h=canvas.clientHeight||720;
  if(canvas.width!==w||canvas.height!==h){canvas.width=w;canvas.height=h;spawn(mode,w,h)}
  const dt=lastT?Math.min(0.05,(ts-lastT)/1000):0.016;
  lastT=ts;
  ctx.clearRect(0,0,w,h);
  ctx.globalCompositeOperation='lighter';
  for(const p of parts){
   p.x+=p.vx*dt;p.y+=p.vy*dt;p.ph+=dt*2.2;
   if(p.y<-60){p.y=h+50;p.x=Math.random()*w}
   if(p.y>h+60){p.y=-40;p.x=Math.random()*w}
   if(p.x<-60)p.x=w+50;if(p.x>w+60)p.x=-50;
   const a=0.22+0.26*(0.5+0.5*Math.sin(p.ph));
   if(mode==='snow'){
    ctx.fillStyle=`rgba(240,248,255,${a+0.25})`;
    ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,Math.PI*2);ctx.fill();
   }else if(mode==='teleport'){
    const g=ctx.createLinearGradient(p.x,p.y,p.x,p.y+45);
    g.addColorStop(0,`rgba(${p.hue},${a+0.35})`);g.addColorStop(1,`rgba(${p.hue},0)`);
    ctx.strokeStyle=g;ctx.lineWidth=p.r;ctx.beginPath();ctx.moveTo(p.x,p.y);ctx.lineTo(p.x,p.y+45);ctx.stroke();
   }else{
    const g=ctx.createRadialGradient(p.x,p.y,0,p.x,p.y,p.r);
    g.addColorStop(0,`rgba(${p.hue},${a*0.95})`);g.addColorStop(0.45,`rgba(${p.hue},${a*0.35})`);g.addColorStop(1,`rgba(${p.hue},0)`);
    ctx.fillStyle=g;ctx.beginPath();ctx.arc(p.x,p.y,p.r,0,Math.PI*2);ctx.fill();
   }
  }
 }

 function setParticles(kind){
  kind=state?.atmosphere===false?'':(kind||'');
  if(kind===mode)return;
  mode=kind;
  if(raf){cancelAnimationFrame(raf);raf=0}
  if(!mode){canvas.hidden=true;return}
  if(!ctx)ctx=canvas.getContext('2d');
  canvas.hidden=false;lastT=0;
  spawn(mode,canvas.clientWidth||1280,canvas.clientHeight||720);
  raf=requestAnimationFrame(tick);
 }

 function apply(fx,seeked){
  const scene=$('scene');
  const on=state?.atmosphere!==false;
  const f=on?(fx||{}):{};
  const scr=f.screen||{};
  scene.classList.toggle('fx-blur',!!f.blur);
  scene.classList.toggle('fx-sepia',!!scr.SEPIATONE);
  scene.classList.toggle('fx-bloom',!!scr.BLOOM);
  scene.classList.toggle('fx-strain',!!scr.STRAIN);
  scene.classList.toggle('fx-monitor',!!scr.MONITOR);

  // Veil: dim (subimagefade) + atmospheric tint (popupbgfade) + bgc
  if(f.tint){
   const [r,g,b,a]=f.tint;
   veil.style.background=`rgba(${r},${g},${b},${Math.min(0.42,a*2.2)})`;
  }else if(f.dim){
   veil.style.background=`rgba(8,11,18,${f.dim})`;
  }else if(f.bgc){
   const [r,g,b]=f.bgc;
   veil.style.background=`rgba(${Math.round(r*0.3)},${Math.round(g*0.3)},${Math.round(b*0.3)},0.32)`;
  }else{
   veil.style.background='transparent';
  }

  // Concentration lines
  if(f.lw){
   lines.hidden=false;
   lines.className=(f.lw[0]==='black'?'black':'')+(f.lw[1]==='strong'?' strong':'');
  }else{
   lines.hidden=true;
  }

  // Flash (colorfade)
  if(f.flash&&!seeked){
   const [r,g,b,dur]=f.flash,ov=$('fadeOverlay');
   ov.style.transition='none';ov.style.background=`rgb(${r},${g},${b})`;ov.style.opacity='0.65';
   void ov.offsetWidth;ov.style.transition=`opacity ${Math.max(0.25,dur)}s ease`;ov.style.opacity='0';
  }

  setParticles(f.pt||'');
 }

 function clear(){
  setParticles('');
  const scene=$('scene');
  scene.classList.remove('fx-blur','fx-sepia','fx-bloom','fx-strain','fx-monitor');
  veil.style.background='transparent';lines.hidden=true;
 }

 return {apply,clear};
})();

// ========================= Image Loader & UI =========================
function positionActor(img){
 const a=img.actor;
 if(!a)return;
 const r=img.stand,scale=a.scale??1;
 if(a.kind==='art'&&r){
  // Unity origin is at screen center, Y increases upwards. Scale about StandZoomPos.
  img.style.left='calc('+a.x+'% + '+(r.cx*scale)+' * var(--stand-unit))';
  img.style.top='calc(50% - '+(r.rootY+(a.y||0)+r.top*scale)+' * var(--stand-unit))';
  img.style.height='calc('+(r.height*scale)+' * var(--stand-unit))';
 }else{
  img.style.left=a.x+'%';
  img.style.top='';
  img.style.height=a.kind==='art'?100*scale+'%':'';
 }
}
async function loadPicture(kind,name,face){
 if(kind!=='art')return api.image(kind,name,face);
 // Pass native-size portraits as binary, not a large string over the UI bridge.
 const res=await fetch(apiUrl('/stand/'+encodeURIComponent(name)+'?face='+encodeURIComponent(face)));
 if(!res.ok)return '';
 return {blob:await res.blob(),stand:JSON.parse(res.headers.get('X-Stand-Layout'))};
}
function applyImageResult(img,key,result){
 if(!img.isConnected||img.dataset.key!==key)return;
 const url=result?.blob?URL.createObjectURL(result.blob):result;
 if(url){
  img.stand=result?.stand;
  positionActor(img);
  img.src=url;img.hidden=false;
  if(result.blob)img.decode().catch(()=>{}).finally(()=>URL.revokeObjectURL(url));
 }
 else{img.hidden=true;img.removeAttribute('src')}
}
function pump(){
 while(busy<3 && pending.length){
  const [img,key,kind,name,face]=pending.shift();
  if(!img.isConnected||img.dataset.key!==key)continue;
  if(!images.has(key)){
   busy++;
   const job=loadPicture(kind,name,face).then(result=>{
    if(!result)images.delete(key);
    return result||'';
   }).catch(()=>{images.delete(key);return ''}).finally(()=>{busy--;pump()});
   images.set(key,job);
   if(images.size>78)images.delete(images.keys().next().value);
  }
  images.get(key).then(url=>applyImageResult(img,key,url));
 }
}
function picture(host,kind,name,face='normal',slow=false){
 if(!name){host.replaceChildren();return}
 let img=host.querySelector('img')||el('img'),key=[kind,name,face].join(':');
 if(img.dataset.key===key&&img.src&&!img.hidden)return;
 if(!img.parentElement){img.hidden=true;host.append(img)}
 img.dataset.key=key;
 if(images.has(key)){
  images.get(key).then(url=>applyImageResult(img,key,url));
  return;
 }
 pending[slow?'push':'unshift']([img,key,kind,name,face]);queueMicrotask(pump);
}

// ========================= Reader 2D/Live2D Pan & Zoom State =========================
const view2d={zoom:1.0,panX:0,panY:0};
function setStandOffset(value){
 const slider=$('standOffset');
 slider.value=Number(value)||0;
 const offset=Number(slider.value);
 state.standOffset=offset;
 $('stage').style.setProperty('--stand-shift',offset+'vh');
 $('standOffsetVal').textContent=offset?(offset>0?'↓':'↑')+Math.abs(offset)+'%':'0%';
}
function apply2dView(){
 const st=$('stage'),bk=$('back');
 // Lay out sprites at the target size before shadow/lighting filters rasterize them.
 if(st.style.getPropertyValue('--stand-zoom')!==String(view2d.zoom)){
  st.classList.add('zooming');
  st.style.inset=(1-view2d.zoom)*50+'%';
  st.style.setProperty('--stand-zoom',view2d.zoom);
  clearTimeout(view2d.zoomTimer);
  view2d.zoomTimer=setTimeout(()=>st.classList.remove('zooming'),120);
 }
 if(view2d.zoom===1&&view2d.panX===0&&view2d.panY===0){
  st.style.transform='';bk.style.transform='';
 }else{
  const pan=`translate(${view2d.panX}px, ${view2d.panY}px)`;
  st.style.transform=pan;bk.style.transform=pan+' scale('+view2d.zoom+')';
 }
}
function getSceneZoom(){return Live2DStage.activeId()?Live2DStage.getZoom():view2d.zoom}
function syncZoomSliderUI(){
 const z=Math.round((getSceneZoom()||1)*100);
 const slider=$('qL2dZoom'),val=$('qL2dZoomVal'),titleEl=$('zoomWrapTitle');
 if(slider)slider.value=Math.max(60,Math.min(200,z));
 if(val)val.textContent=z+'%';
 if(titleEl)titleEl.textContent=Live2DStage.activeId()?'Live2D 画面缩放':'2D 画面缩放';
}
function setSceneZoom(z){
 let actual;
 if(Live2DStage.activeId()){
  actual=Live2DStage.setZoom(z);
 }else{
  view2d.zoom=Math.max(0.5,Math.min(3.0,z));
  apply2dView();
  actual=view2d.zoom;
 }
 syncZoomSliderUI();
 return actual;
}
function resetSceneView(){
 if(Live2DStage.activeId())Live2DStage.resetView();
 view2d.zoom=1.0;view2d.panX=0;view2d.panY=0;apply2dView();
 syncZoomSliderUI();
}
function setPanMode(on){
 panMode=!!on;
 $('reader').classList.toggle('pan-mode',panMode);
 $('panBtn').classList.toggle('on',panMode);
 $('panHintBadge').hidden=!panMode;
 if(!panMode)$('reader').classList.remove('panning');
}

// ========================= Typewriter Subtitle Engine =========================
const TEXT_SPEEDS={
 instant:{label:'瞬间',cps:0},
 fast:{label:'快速',cps:65},
 normal:{label:'标准',cps:36},
 slow:{label:'慢速',cps:20}
};
const TEXT_SPEED_ORDER=['normal','fast','slow','instant'];
function syncTextSpeedBtn(){
 const sp=TEXT_SPEEDS[state?.textSpeed]||TEXT_SPEEDS.normal;
 const btn=$('textSpeedBtn');
 if(btn){
  btn.textContent='字速：'+sp.label;
  btn.classList.toggle('on',state?.textSpeed==='instant');
 }
}
const Typewriter=(()=>{
 let active=false,raf=0,chars=[],origChars=[],fullMain='',fullOrig='',shown=0,acc=0,pauseMs=0,lastTs=0,doneCb=null;

 function clearClasses(){
  $('line').classList.remove('typing');
  $('caption').classList.remove('typing');
 }

 function stop(){
  if(raf){cancelAnimationFrame(raf);raf=0}
  active=false;doneCb=null;
  clearClasses();
 }

 function finish(){
  if(raf){cancelAnimationFrame(raf);raf=0}
  const cb=doneCb;doneCb=null;
  active=false;
  $('line').textContent=fullMain;
  $('original').textContent=fullOrig;
  $('original').hidden=!fullOrig;
  clearClasses();
  if(cb)cb();
 }

 function punctPause(ch,cps){
  const scale=36/Math.max(18,cps);
  if('。！？…\n!?'.includes(ch))return 115*scale;
  if('、，,;；：:'.includes(ch))return 50*scale;
  return 0;
 }

 function step(ts){
  if(!active)return;
  const speedCfg=TEXT_SPEEDS[state?.textSpeed]||TEXT_SPEEDS.normal;
  if(!speedCfg.cps){finish();return}
  const dt=lastTs?Math.min(80,Math.max(0,ts-lastTs)):16;
  lastTs=ts;
  if(pauseMs>0){
   pauseMs-=dt;
   if(pauseMs>0){raf=requestAnimationFrame(step);return}
  }
  acc+=(dt/1000)*speedCfg.cps;
  let stepped=false;
  while(acc>=1&&shown<chars.length){
   acc-=1;
   const ch=chars[shown++];
   stepped=true;
   const p=punctPause(ch,speedCfg.cps);
   if(p>0){pauseMs=p;acc=0;break}
  }
  if(stepped){
   $('line').textContent=chars.slice(0,shown).join('');
   if(origChars.length){
    const oCount=Math.min(origChars.length,Math.max(1,Math.round((origChars.length*shown)/Math.max(1,chars.length))));
    $('original').textContent=origChars.slice(0,oCount).join('');
   }
  }
  if(shown>=chars.length){finish();return}
  raf=requestAnimationFrame(step);
 }

 function start(mainText,origText,onDone){
  stop();
  fullMain=mainText||'';
  fullOrig=origText||'';
  chars=Array.from(fullMain);
  origChars=Array.from(fullOrig);
  const speedCfg=TEXT_SPEEDS[state?.textSpeed]||TEXT_SPEEDS.normal;
  if(!speedCfg.cps||!chars.length){
   $('line').textContent=fullMain;
   $('original').textContent=fullOrig;
   $('original').hidden=!fullOrig;
   if(onDone)onDone();
   return;
  }
  active=true;shown=0;acc=0;pauseMs=0;lastTs=0;doneCb=onDone||null;
  $('line').textContent='';
  $('original').textContent='';
  $('original').hidden=!fullOrig;
  $('line').classList.add('typing');
  $('caption').classList.add('typing');
  raf=requestAnimationFrame(step);
 }

 return {start,finish,stop,isTyping:()=>active};
})();

// ========================= Character Sprite Preview Studio =========================
const SpriteStudio=(()=>{
 const FACE_LABELS={
  default:'默认',normal:'常规',happy:'开心',smile:'微笑',fun:'愉快',shy:'害羞',
  sad:'悲伤',anger:'生气',angry:'生气',surprise:'惊讶',serious:'认真',fear:'害怕',
  pain:'痛苦',cry:'哭泣',sleep:'睡眠',close:'闭眼',smug:'得意',wink:'眨眼',
  trouble:'困扰',love:'心动',blush:'脸红',ecstasy:'陶醉',shock:'震惊',
  thinking:'思考',worried:'担忧',confused:'困惑',determined:'坚定',
  unique01:'特殊 1',unique02:'特殊 2',unique03:'特殊 3',unique04:'特殊 4'
 };
 let opened=false,catalog=null,searchQ='',charId='',standIdx=0,options=null;
 let face='default',pose=0,partsState={},bgMode='checker';
 let zoom=1.0,panX=0,panY=0,optToken=0,imgToken=0,ldTimer=0,bound=false;
 const loadedUrls=new Set();

 const faceLabel=f=>{
  const low=(f||'').toLowerCase();
  if(FACE_LABELS[low])return FACE_LABELS[low];
  const m=low.match(/^unique0?(\d+)$/);
  if(m)return '特殊 '+m[1];
  return f||'默认';
 };

 function spriteHttpUrl(kind,artId,faceName,poseNum,partsObj){
  const qs=new URLSearchParams();
  if(faceName)qs.set('face',faceName);
  if(poseNum)qs.set('pose',String(poseNum));
  const keys=Object.keys(partsObj||{}).sort();
  if(keys.length){
   const obj={};
   for(const k of keys)obj[k]=!!partsObj[k];
   qs.set('parts',JSON.stringify(obj));
  }
  return apiUrl('/preview/sprite/'+encodeURIComponent(kind)+'/'+encodeURIComponent(artId)+'?'+qs.toString());
 }

 function applyTransform(){
  const sp=$('studioSprite');
  sp.style.setProperty('--sprite-zoom',zoom);
  sp.style.transform=`translate(${panX}px, ${panY}px) scale(var(--pixel-zoom,1))`;
  const pct=Math.round(zoom*100);
  $('studioZoom').value=Math.max(30,Math.min(300,pct));
  $('studioZoomVal').textContent=pct+'%';
  $('studioZoomReadout').textContent=pct+'%';
  for(const b of $('studioQuickZoom').querySelectorAll('button')){
   const v=b.dataset.z;
   b.classList.toggle('on',v!=='reset'&&Math.abs(zoom-Number(v))<0.02);
  }
 }

 function resetView(){zoom=1.0;panX=0;panY=0;applyTransform()}

 function currentChar(){return catalog?.characters?.find(c=>c.id===charId)||catalog?.characters?.[0]||null}
 function currentStand(){const c=currentChar();return c?.stands?.[standIdx]||c?.stands?.[0]||null}

 function updateHeader(){
  const c=currentChar(),s=currentStand();
  $('studioTitle').textContent=c?c.name:'立绘预览';
  const bits=[];
  if(s)bits.push(s.label||s.id);
  if(face)bits.push(faceLabel(face));
  if(pose>0)bits.push('姿势 '+pose);
  $('studioMeta').textContent=bits.join(' · ');
 }

 function renderCharList(){
  const list=$('studioCharList');
  list.replaceChildren();
  const all=catalog?.characters||[];
  const q=searchQ.toLowerCase().trim();
  const shown=q?all.filter(c=>[c.name,c.jp,c.id,...(c.stands||[]).map(s=>s.id+' '+(s.label||''))].some(v=>(v||'').toLowerCase().includes(q))):all;
  $('studioCharCount').textContent=shown.length+' / '+all.length;
  for(const c of shown){
   const b=button('studioCharBtn'+(c.id===charId?' on':''),'',()=>selectChar(c.id));
   b.dataset.id=c.id;b.title=c.name+(c.jp&&c.jp!==c.name?' / '+c.jp:'');
   const hasImg=!!(c.avatar||c.stands?.[0]);
   const ava=el('span','studioCharAva',hasImg?'':(c.name||'?')[0]);
   if(c.avatar)picture(ava,'avatar',c.avatar,'normal',true);
   else if(c.stands?.[0])picture(ava,c.stands[0].kind,c.stands[0].id,'normal',true);
   b.append(ava,el('span','',c.name));
   list.append(b);
  }
  if(!shown.length)list.append(el('div','studioMuted','没有匹配的角色'));
 }

 function renderStands(){
  const host=$('studioStands'),c=currentChar();
  host.replaceChildren();
  const stands=c?.stands||[];
  $('studioStandCount').textContent=stands.length+' 项';
  $('studioStandSec').hidden=!stands.length;
  stands.forEach((s,i)=>{
   const tag=s.kind==='dot'?'[像素] ':'';
   const lbl=tag+(s.label||s.id);
   const b=button('chip'+(i===standIdx?' on':''),lbl,()=>selectStand(i));
   b.dataset.standId=s.id;b.dataset.kind=s.kind;b.title=s.kind+': '+s.id;
   host.append(b);
  });
 }

 function renderOptions(){
  const fHost=$('studioFaces'),pHost=$('studioPoses'),partHost=$('studioParts');
  fHost.replaceChildren();pHost.replaceChildren();partHost.replaceChildren();
  const faces=options?.faces||[];
  $('studioFaceCount').textContent=faces.length+' 种';
  $('studioFaceSec').hidden=!faces.length;
  for(const f of faces){
   const lbl=faceLabel(f);
   const b=button('chip'+(f===face?' on':''),lbl,()=>{
    if(face===f)return;
    face=f;
    fHost.querySelectorAll('.chip').forEach(x=>x.classList.toggle('on',x.dataset.face===face));
    updateHeader();renderPreview();
   });
   b.dataset.face=f;b.title=f;
   fHost.append(b);
  }

  const poses=options?.poses||[];
  $('studioPoseSec').hidden=!poses.length;
  for(const p of poses){
   const b=button('chip'+(p===pose?' on':''),'姿势 '+p,()=>{
    if(pose===p)return;
    pose=p;
    pHost.querySelectorAll('.chip').forEach(x=>x.classList.toggle('on',Number(x.dataset.pose)===pose));
    updateHeader();renderPreview();
   });
   b.dataset.pose=String(p);b.title='Pose0'+p;
   pHost.append(b);
  }

  const parts=options?.parts||[];
  $('studioPartsSec').hidden=!parts.length;
  for(const pt of parts){
   const on=!!partsState[pt.id];
   const b=button('toggleChip'+(on?' on':''),pt.name,()=>{
    partsState[pt.id]=!partsState[pt.id];
    b.classList.toggle('on',!!partsState[pt.id]);
    renderPreview();
   });
   b.dataset.partId=pt.id;b.title=pt.id+' ('+(pt.layer==='back'?'后层':'前层')+')';
   partHost.append(b);
  }
 }

 function renderBgs(){
  const host=$('studioBgs');
  host.replaceChildren();
  const bgs=catalog?.backgrounds||[];
  $('studioBgCount').textContent=(bgs.length+2)+' 种';
  const mkPreset=(mode,cls,label)=>{
   const b=button('studioBgBtn '+cls+(bgMode===mode?' on':''),'',()=>setBg(mode));
   b.dataset.bg=mode;b.append(el('span','',label));
   host.append(b);
  };
  mkPreset('checker','checker','透明/暗底');
  mkPreset('dark','dark','纯暗底');
  for(const bg of bgs){
   const b=button('studioBgBtn'+(bgMode===bg.id?' on':''),'',()=>setBg(bg.id));
   b.dataset.bg=bg.id;b.title=bg.label||bg.id;
   const img=el('img');
   img.alt='';img.loading='lazy';img.decoding='async';
   img.src=apiUrl('/preview/bg_thumb/'+encodeURIComponent(bg.id));
   b.append(img,el('span','',bg.label||bg.id));
   host.append(b);
  }
 }

 function setBg(mode){
  bgMode=mode||'checker';
  $('studioBgs').querySelectorAll('.studioBgBtn').forEach(b=>b.classList.toggle('on',b.dataset.bg===bgMode));
  const stage=$('studioStage'),bgHost=$('studioBg');
  if(bgMode==='checker'){
   stage.classList.add('checker');bgHost.replaceChildren();
  }else if(bgMode==='dark'){
   stage.classList.remove('checker');bgHost.replaceChildren();
  }else{
   stage.classList.remove('checker');
   let img=bgHost.querySelector('img')||el('img');
   img.alt='';img.decoding='async';
   img.src=apiUrl('/preview/bg/'+encodeURIComponent(bgMode));
   if(!img.parentNode)bgHost.replaceChildren(img);
  }
 }

 function renderPreview(){
  const s=currentStand();
  const sp=$('studioSprite'),empty=$('studioEmpty'),ld=$('studioLoading');
  clearTimeout(ldTimer);
  if(!s){sp.hidden=true;empty.hidden=false;ld.hidden=true;return}
  sp.classList.toggle('full-art',s.kind==='art');
  const url=spriteHttpUrl(s.kind,s.id,face||'default',pose||0,partsState);
  const tok=++imgToken;
  if(loadedUrls.has(url)){
   sp.classList.remove('loading');ld.hidden=true;empty.hidden=true;
   if(sp.src!==url)sp.src=url;
   sp.hidden=false;
   return;
  }
  empty.hidden=true;
  ldTimer=setTimeout(()=>{if(tok===imgToken){sp.classList.add('loading');ld.hidden=false}},120);
  const pre=new Image();
  pre.decoding='async';
  pre.onload=()=>{
   if(tok!==imgToken)return;
   clearTimeout(ldTimer);
   loadedUrls.add(url);
   if(loadedUrls.size>180)loadedUrls.delete(loadedUrls.values().next().value);
   sp.src=url;sp.hidden=false;empty.hidden=true;
   sp.classList.remove('loading');ld.hidden=true;
  };
  pre.onerror=()=>{
   if(tok!==imgToken)return;
   clearTimeout(ldTimer);
   sp.classList.remove('loading');ld.hidden=true;
   sp.hidden=true;empty.hidden=false;
  };
  pre.src=url;
 }

 async function selectStand(index){
  const c=currentChar();
  if(!c||!c.stands?.length)return;
  standIdx=Math.max(0,Math.min(c.stands.length-1,index));
  $('studioStands').querySelectorAll('.chip').forEach((b,i)=>b.classList.toggle('on',i===standIdx));
  const s=currentStand();
  const tok=++optToken;
  try{
   const opt=await api.sprite_options(s.kind,s.id);
   if(tok!==optToken)return;
   options=opt||{faces:['default'],defaultFace:'default',poses:[],defaultPose:0,parts:[]};
   face=options.defaultFace||options.faces?.[0]||'default';
   pose=options.defaultPose||0;
   partsState={};
   for(const pt of options.parts||[])partsState[pt.id]=!!pt.defaultOn;
   renderOptions();
   updateHeader();
   renderPreview();
  }catch(err){
   console.error('sprite_options failed',err);
   if(tok===optToken){$('studioLoading').hidden=true;notify('读取立绘选项失败')}
  }
 }

 async function selectChar(id){
  const c=catalog?.characters?.find(x=>x.id===id)||catalog?.characters?.[0];
  if(!c)return;
  charId=c.id;standIdx=0;
  $('studioCharList').querySelectorAll('.studioCharBtn').forEach(b=>b.classList.toggle('on',b.dataset.id===charId));
  renderStands();
  resetView();
  await selectStand(0);
 }

 function bindEvents(){
  if(bound)return;
  bound=true;
  $('studioBack').onclick=close;
  $('studioReset').onclick=()=>resetView();
  $('studioTogglePanel').onclick=()=>{
   const collapsed=$('studio').classList.toggle('panel-collapsed');
   $('studioTogglePanel').textContent=collapsed?'展开面板':'收起面板';
   $('studioTogglePanel').classList.toggle('on',collapsed);
  };
  $('studioHide').onclick=()=>$('studio').classList.toggle('clean');
  $('studioFull').onclick=()=>api.fullscreen();
  $('studioSearch').oninput=()=>{searchQ=$('studioSearch').value;renderCharList()};
  $('studioSearchClear').onclick=()=>{searchQ='';$('studioSearch').value='';renderCharList();$('studioSearch').focus()};
  $('studioPartsReset').onclick=()=>{
   if(!options?.parts)return;
   for(const pt of options.parts)partsState[pt.id]=!!pt.defaultOn;
   $('studioParts').querySelectorAll('.toggleChip').forEach(b=>b.classList.toggle('on',!!partsState[b.dataset.partId]));
   renderPreview();
  };
  $('studioZoom').oninput=()=>{zoom=+$('studioZoom').value/100;applyTransform()};
  for(const b of $('studioQuickZoom').querySelectorAll('button')){
   b.onclick=()=>{
    if(b.dataset.z==='reset')resetView();
    else{zoom=Number(b.dataset.z);applyTransform()}
   };
  }

  // Smooth drag-to-pan, wheel zoom, double-click reset on #studioViewport
  const vp=$('studioViewport'),stage=$('studioStage');
  let drag=null;
  vp.addEventListener('pointerdown',e=>{
   if(e.button!==0)return;
   drag={id:e.pointerId,sx:e.clientX,sy:e.clientY,ox:panX,oy:panY,moved:false};
   try{vp.setPointerCapture(e.pointerId)}catch{}
  });
  vp.addEventListener('pointermove',e=>{
   if(!drag||e.pointerId!==drag.id)return;
   const dx=e.clientX-drag.sx,dy=e.clientY-drag.sy;
   if(!drag.moved&&Math.hypot(dx,dy)>=3){
    drag.moved=true;
    vp.classList.add('dragging');stage.classList.add('dragging');
   }
   if(drag.moved){
    panX=Math.max(-1600,Math.min(1600,drag.ox+dx));
    panY=Math.max(-1200,Math.min(1200,drag.oy+dy));
    applyTransform();
   }
  });
  const endDrag=e=>{
   if(!drag||e.pointerId!==drag.id)return;
   const wasMoved=drag.moved;
   try{vp.releasePointerCapture(e.pointerId)}catch{}
   drag=null;
   vp.classList.remove('dragging');stage.classList.remove('dragging');
   if(!wasMoved&&$('studio').classList.contains('clean'))$('studio').classList.remove('clean');
  };
  vp.addEventListener('pointerup',endDrag);
  vp.addEventListener('pointercancel',endDrag);
  vp.addEventListener('dblclick',()=>{resetView()});
  vp.addEventListener('wheel',e=>{
   e.preventDefault();
   zoom=Math.max(0.3,Math.min(3.0,zoom*(e.deltaY<0?1.1:1/1.1)));
   applyTransform();
  },{passive:false});
 }

 async function open(preferredGroupId=''){
  bindEvents();
  if(!catalog){
   try{catalog=await api.preview_catalog()}
   catch(err){console.error(err);notify('加载立绘目录失败');return}
  }
  if(!catalog?.characters?.length){notify('本机暂无已缓存的角色立绘');return}
  opened=true;
  $('studio').hidden=false;
  $('studio').classList.remove('clean');
  renderBgs();
  setBg(bgMode);
  let target=preferredGroupId&&catalog.characters.find(c=>c.id===preferredGroupId);
  if(!target&&preferredGroupId&&db){
   const g=db.groups.find(x=>x.id===preferredGroupId);
   if(g)target=catalog.characters.find(c=>c.name===g.name||(g.hero&&c.stands?.some(s=>s.id===g.hero))||(g.avatar&&c.avatar===g.avatar));
  }
  if(!target)target=currentChar()||catalog.characters[0];
  charId=target.id;
  searchQ='';$('studioSearch').value='';
  renderCharList();
  $('studioCharList').querySelector('.on')?.scrollIntoView({block:'nearest'});
  await selectChar(charId);
 }

 function close(){
  opened=false;
  clearTimeout(ldTimer);
  $('studio').hidden=true;
  $('studio').classList.remove('clean');
 }

 function invalidate(){catalog=null;loadedUrls.clear()}

 function handleKey(e){
  if(!opened)return false;
  if(document.activeElement===$('studioSearch')){
   if(e.key==='Escape'){$('studioSearch').blur();e.preventDefault();return true}
   return false;
  }
  const k=e.key.length===1?e.key.toLowerCase():e.key;
  if(k==='Escape'){
   e.preventDefault();
   if($('studio').classList.contains('clean'))$('studio').classList.remove('clean');
   else close();
   return true;
  }
  if(k==='h'){e.preventDefault();$('studio').classList.toggle('clean');return true}
  if(k==='f'){e.preventDefault();api.fullscreen();return true}
  if(k==='r'||k==='0'){e.preventDefault();resetView();return true}
  return false;
 }

 return {open,close,invalidate,handleKey,isOpen:()=>opened};
})();
function matches(e){
 const g=groupOf(e);
 return (state.showUncached||e.cached) && (!state.cnOnly||e.zh>0) && (!query||[e.title,e.jp,e.key,g.name,g.jp,e.series].some(v=>v.toLowerCase().includes(query))) &&
 (tab==='star'?state.stars.includes(e.key):tab==='recent'?state.read[e.key]:g.section===tab);
}
function select(g){
 group=g.id;filter='';state.group=group;save();
 $('groups').querySelectorAll('button').forEach(n=>n.classList.toggle('on',n.dataset.id===group));
 showEntries();
}
function render(){
 const list=$('groups'),all=db.entries.filter(matches);
 document.querySelectorAll('nav button').forEach(b=>b.classList.toggle('on',b.dataset.tab===tab));
 $('heading').textContent=headings[tab];$('search').value=query;
 list.replaceChildren();list.className=tab==='cast'?'grid':'';
 const groups=db.groups.filter(g=>all.some(e=>e.group===g.id));
 if(['star','recent'].includes(tab))groups.unshift({id:'all',name:tab==='star'?'全部收藏':'全部记录'});
 if(!groups.some(g=>g.id===group))group=groups[0]?.id||'';
 $('count').textContent=tab==='cast'?groups.length+' 人':all.length+' 段';
 for(let g of groups){
  const total=all.filter(e=>g.id==='all'||e.group===g.id).length;
  let b=button((tab==='cast'?'tile':'folder')+(g.id===group?' on':''),'',()=>select(g));
  b.dataset.id=g.id;b.title=g.name+(g.jp&&g.jp!==g.name?' / '+g.jp:'');
  if(tab==='cast'){
   let av=el('div','avatar',g.name[0]);
   if(g.avatar||g.hero)picture(av,g.avatar?'avatar':'art',g.avatar||g.hero,'normal',true);
   av.append(el('b','',total));b.append(av,el('span','',g.name));
  }else b.append(el('div','',g.name),el('small','',total+' 段'));
  list.append(b);
 }
 if(!groups.length)list.append(el('div','empty','没有匹配的剧情'));
 showEntries();
}
function showEntries(){
 const g=db.groups.find(g=>g.id===group);
 let items=db.entries.filter(e=>matches(e)&&(group==='all'||e.group===group));
 if(tab==='recent')items.sort((a,b)=>state.read[b.key].t-state.read[a.key].t);
 const categories=[...new Set(items.map(e=>e.series))];
 if(!categories.includes(filter))filter='';
 const filters=$('filters');filters.replaceChildren();
 for(let c of ['',...categories]){
  if(categories.length===1&&c)continue;
  let count=items.filter(e=>!c||e.series===c).length;
  filters.append(button(c===filter?'on':'',(c||'全部')+'  '+count,()=>{filter=c;showEntries()}));
 }
 visible=items.filter(e=>!filter||e.series===filter);
 const filterMissing=visible.filter(e=>e.needsDownload);
 $('dlFilterBtn').hidden=!filterMissing.length;
 if(filterMissing.length){
  const fLabel=filter?'下载'+filter+'全部':'下载全部未缓存';
  $('dlFilterBtn').textContent='⬇ '+fLabel+' ('+filterMissing.length+')';
  $('dlFilterBtn').title='将当前筛选列表中的 '+filterMissing.length+' 段素材一键加入下载队列';
  $('dlFilterBtn').onclick=()=>requestDownload(filterMissing.map(e=>e.key),(g?.name?g.name+' · ':'')+(filter||'全部'));
 }
 const playable=visible.filter(e=>e.cached);
 let last=playable.filter(e=>state.read[e.key]&&!state.read[e.key].done).sort((a,b)=>state.read[b.key].t-state.read[a.key].t)[0];
 const target=last||playable.find(e=>!state.read[e.key]?.done)||playable[0];
 const h=g||(target&&groupOf(target));
 $('eyebrow').textContent=tab==='cast'?'CHARACTER   /   角色回想':tab==='mas'?'MAIN STORY':tab==='evs'?'EVENT STORY':'MY LIBRARY';
 $('name').textContent=g?.name||headings[tab];
 const groupAll=db.entries.filter(e=>group==='all'||e.group===group);
 const groupMissing=groupAll.filter(e=>e.needsDownload);
 $('sub').textContent=(g?.jp&&g.jp!==g.name?g.jp+'　·　':'')+playable.length+' 段已缓存'+(groupAll.length>playable.length?' / 共 '+groupAll.length+' 段':'')+'　·　'+playable.filter(e=>e.zh).length+' 段有汉化';
 $('portrait').className=h?.hero?'':'icon';
 picture($('portrait'),h?.hero?'art':'avatar',h?.hero||h?.avatar);
 picture($('panorama'),'bg',h?.bg||db.backdrops[1]||db.backdrops[0]);
 $('resume').hidden=!target;$('resume').textContent=last?'▶　继续阅读':target&&state.read[target.key]?.done?'▶　重新播放':'▶　开始播放';
 $('resume').onclick=()=>start(target);
 $('heroPreview').hidden=!(tab==='cast'&&g&&g.id!=='all');
 $('heroPreview').onclick=()=>SpriteStudio.open(g?.id||'');
 $('downloadGroup').hidden=!(g&&g.id!=='all'&&groupMissing.length);
 if(!$('downloadGroup').hidden){
  $('downloadGroup').textContent='⬇ 下载本组素材 ('+groupMissing.length+')';
  $('downloadGroup').onclick=()=>requestDownload(groupMissing.map(e=>e.key),g.name);
 }
 const entries=$('entries');entries.replaceChildren();entries.scrollTop=0;
 if(!visible.length){
  const emptyBox=el('div','empty',tab==='star'?'点击剧情旁的 ☆，将喜欢的故事放在这里。':tab==='recent'?'播放过的剧情会显示在这里。':db.entries.length?'试试其他关键词，或勾选「显示未缓存」/ 取消「仅有汉化」。':db.standaloneMode?'当前为独立模式，尚未检测到本地游戏资源。请导入 .dabpack 资源包开始离线观看。':'还没有找到可读的剧情。请在游戏中加载剧情后再同步，或导入 .dabpack 资源包。');
  if(!db.entries.length||(db.standaloneMode&&!(db.cachedTotal>0))){
   emptyBox.append(el('br'),button('packImportCta','导入资源包 (.dabpack)',()=>PackManager.open('import')));
  }
  entries.append(emptyBox);
 }
 visible.forEach((e,i)=>{
  let row=el('div','episode'+(e.cached?'':' uncached')),info=button('title','',()=>e.cached?start(e):requestDownload([e.key],title(e))),meta=el('div','meta'),r=state.read[e.key];
  row.title=txt(e.desc||e.jp)+'\n'+e.key;
  info.append(el('span','textTitle',(group==='all'?groupOf(e).name+' · ':'')+title(e)),meta);
  meta.append(el('span','',e.series));
  if(!e.cached){
   meta.append(el('span','badge-dim','未缓存'));
   if(e.live)meta.append(el('span','badge-dim','含 Live2D'));
   if(e.zhOnline)meta.append(el('span','trans','有 AbyssMod 汉化'));
  }else{
   meta.append(el('span',e.zh?'trans':'',e.zh===e.lines?'简中':e.zh?'部分汉化':e.zhOnline?'简中(自动拉取)':'日文'));
   if(e.live)meta.append(el('span',e.liveReady?'badge-l2d':'badge-dim',e.liveReady?'Live2D':'Live2D 未缓存'));
   if(e.voiceTotal>0)meta.append(el('span',e.voiceHave?'badge-voice':'badge-dim',e.voiceHave===e.voiceTotal?'全语音':e.voiceHave?'语音 '+e.voiceHave+'/'+e.voiceTotal:'语音未缓存'));
   meta.append(el('span','',e.lines+' 句'));
   if(r)meta.append(el('span','mark',r.done?'已读':'读至 '+(r.i+1)+' 句'));
  }
  const fav=state.stars.includes(e.key);
  let star=button('star',fav?'★':'☆',()=>{
   state.stars=fav?state.stars.filter(x=>x!==e.key):[...state.stars,e.key];save();
   let pos=entries.scrollTop;render();entries.scrollTop=pos;
  });
  star.title=fav?'取消收藏':'加入收藏';
  row.append(el('div','index',String(i+1).padStart(2,'0')),info);
  if(e.needsDownload){
   let dl=button('dlBtn',e.cached?'⬇ 补全':'⬇ 下载',()=>requestDownload([e.key],title(e)));
   dl.title='通过已登录运行的游戏，调用官方 Addressables 接口下载本段所需素材到 Caches';
   row.append(dl);
  }
  if(e.cached){
   let native=button('native','原生',()=>nativePlay(e,native));
   native.title='交给已运行的游戏和 BepInEx 插件播放';
   row.append(star,native,el('div','arrow','▶'));
   if(r){let track=el('div','track');track.style.width=(r.done?100:100*(r.i+1)/e.lines)+'%';row.append(track)}
  }else{
   row.append(star);
  }
  row.onclick=ev=>{if(!ev.target.closest('button')){e.cached?start(e):requestDownload([e.key],title(e))}};entries.append(row);
 });
}

// ========================= Download Queue & Quiet In-Place Refresh =========================
const DownloadQueue=(()=>{
 const ITEM_LABELS={queued:'等待中',active:'下载中',done:'已完成',failed:'失败'};
 const ACTIVE_STATES=new Set(['launching','waiting_login','downloading']);
 let pollTimer=null,refreshing=false,lastStatus=null;

 async function quietRefresh(){
  if(refreshing||scanning||current)return;
  refreshing=true;
  try{
   const scrollG=$('groups').scrollTop,scrollE=$('entries').scrollTop;
   const fresh=await api.library(true);
   if(fresh){
    db=fresh;images.clear();pending=[];SpriteStudio.invalidate();
    updateHeaderStats();render();
    $('groups').scrollTop=scrollG;$('entries').scrollTop=scrollE;
    if(DownloadCenter.isOpen())DownloadCenter.refresh(true);
   }
   if(api&&api.ack_queue_refresh)await api.ack_queue_refresh();
   notify('下载完成，已自动更新剧场列表！');
  }catch(err){console.error('quietRefresh failed',err)}
  finally{refreshing=false}
 }

 function renderStatus(q){
  if(!q)return;
  lastStatus=q;
  const items=q.queue||[];
  const isActive=ACTIVE_STATES.has(q.state);
  const pendingCount=items.filter(it=>it.status==='queued'||it.status==='active').length;
  const prog=q.activeProgress||{};
  const pct=Math.max(0,Math.min(100,Math.round((prog.percent||0)*100)));

  // Footer status pill & queue badge
  $('dlBar').hidden=!isActive;
  if(isActive){
   const msg=prog.message||q.message||(q.state==='launching'?'正在唤醒游戏…':q.state==='waiting_login'?'等待游戏登录…':'下载中…');
   $('dlText').textContent=q.state==='downloading'?(msg+' '+pct+'%'):msg;
   $('dlFill').style.width=(q.state==='downloading'?pct:18)+'%';
   $('dlQueueCount').textContent=String(pendingCount||q.totalCount||0);
  }
  const badgeVal=pendingCount||q.totalCount||0;
  $('dlQueueBtnCount').hidden=!badgeVal;
  $('dlQueueBtnCount').textContent=String(badgeVal);
  $('dlCenterQueueBadge').hidden=!badgeVal;
  $('dlCenterQueueBadge').textContent=String(badgeVal);
  $('dlCenterWake').textContent=q.gameOnline?'切换至游戏窗口':'启动/唤醒游戏';
  const popOpen=!$('dlQueuePop').hidden;
  $('dlBar').classList.toggle('open',popOpen);
  $('dlQueueBtn').classList.toggle('on',popOpen);
  $('dlCenterOpenQueue').classList.toggle('on',popOpen);

  // Drawer header status pill
  const stEl=$('dlQueueStatus');
  let stText='游戏未启动',stCls='offline';
  if(q.state==='downloading'){stText='下载中';stCls='downloading'}
  else if(q.state==='launching'){stText='唤醒游戏中';stCls='launching'}
  else if(q.state==='waiting_login'){stText='等待游戏登录';stCls='waiting'}
  else if(q.state==='done'){stText='已完成';stCls='ready'}
  else if(q.state==='cancelled'){stText='已取消';stCls='offline'}
  else if(q.gameReady){stText='游戏就绪';stCls='ready'}
  else if(q.gameOnline){stText='等待登录';stCls='waiting'}
  stEl.textContent=stText;
  stEl.className='dlQueueStatus '+stCls;

  // Action buttons
  $('dlLaunchGame').textContent=q.gameOnline?'切换至游戏窗口':'启动/唤醒游戏';
  $('dlClearQueue').disabled=!items.length;
  $('dlCancelQueue').disabled=!isActive;

  // Active download card
  const showActive=isActive||!!q.active;
  $('dlQueueActive').hidden=!showActive;
  if(showActive){
   const actItem=items.find(it=>it.key===q.active);
   $('dlActiveTitle').textContent=actItem?.title||q.active||(q.state==='launching'?'正在唤醒游戏…':'等待游戏就绪…');
   $('dlActivePct').textContent=q.state==='downloading'?(pct+'%'):(q.state==='waiting_login'?'等待登录':'启动中');
   $('dlActiveFill').style.width=(q.state==='downloading'?pct:16)+'%';
   $('dlActiveMsg').textContent=prog.message||q.message||'';
  }

  // Queue list
  const list=$('dlQueueList');
  list.replaceChildren();
  if(!items.length){
   list.append(el('div','dlQueueEmpty','当前队列为空'));
  }else{
   for(const it of items){
    const row=el('div','dlQueueItem '+(it.status||'queued'));
    const dot=el('i','dlDot');
    const titleSpan=el('span','dlQueueTitle',it.title||it.key);
    titleSpan.title=it.title?it.title+' ('+it.key+')':it.key;
    const stateSpan=el('span','dlQueueState',ITEM_LABELS[it.status]||it.status||'');
    const rm=button('dlQueueRm','×',async ev=>{
     ev.stopPropagation();
     try{renderStatus(await api.remove_queue_item(it.key))}catch{}
    });
    rm.title='从队列移除';
    row.append(dot,titleSpan,stateSpan,rm);
    list.append(row);
   }
  }

  // Notify Download Center so queued/active badges update in real time
  DownloadCenter.syncQueue(q);

  // Trigger ONE quiet in-place refresh when the queue finishes
  if(q.needsRefresh&&!isActive&&!current){
   quietRefresh();
  }

  // Manage polling lifecycle
  if(isActive||popOpen)ensurePolling();
  else stopPolling();
 }

 async function pollOnce(){
  if(!api||!api.queue_status)return;
  try{renderStatus(await api.queue_status())}catch{}
 }

 function ensurePolling(){
  if(pollTimer)return;
  pollTimer=setInterval(pollOnce,900);
 }

 function stopPolling(){
  if(pollTimer){clearInterval(pollTimer);pollTimer=null}
 }

 async function enqueue(keys,labelText){
  if(!keys||!keys.length)return;
  try{
   const res=await api.enqueue_downloads(keys,true);
   if(res&&res.status==='queued'){
    if(res.queue)renderStatus(res.queue);
    else pollOnce();
    ensurePolling();
    const count=res.added||res.total||keys.length;
    if(res.launched&&res.launched.ok&&res.launched.method!=='already_running'){
     notify('已加入队列 ('+count+' 段)，正在通过 DMM 唤醒游戏，请在游戏窗口完成登录…');
    }else if(res.queue&&!res.queue.gameOnline&&(!res.launched||!res.launched.ok)){
     notify('已加入队列 ('+count+' 段)，请先通过 DMM 启动并登录游戏。');
    }else{
     notify('已加入下载队列：「'+labelText+'」('+count+' 段)');
    }
   }else{
    notify(res?.message||'未能加入下载队列（未找到需要下载的有效剧情）。');
   }
  }catch(err){console.error(err);notify('加入下载队列失败，请稍后重试。')}
 }

 async function toggleDrawer(force){
  const pop=$('dlQueuePop');
 const nextOpen=force!==undefined?!!force:pop.hidden;
 pop.hidden=!nextOpen;
 $('dlBar').classList.toggle('open',nextOpen);
 $('dlQueueBtn').classList.toggle('on',nextOpen);
 $('dlCenterOpenQueue').classList.toggle('on',nextOpen);
  if(nextOpen){await pollOnce();ensurePolling()}
  else if(!lastStatus||!ACTIVE_STATES.has(lastStatus.state))stopPolling();
 }

 async function wakeGame(){
  if(!api||!api.launch_game)return;
  try{
   const res=await api.launch_game();
   notify(res?.message||(res?.ok?'已唤醒游戏':'未找到 DMM 启动入口，请手动启动游戏。'));
   await pollOnce();
  }catch{notify('唤醒游戏失败，请通过 DMM 手动启动。')}
 }

 async function clearAll(){
  if(!api||!api.clear_queue)return;
  try{renderStatus(await api.clear_queue());notify('已清空下载队列')}catch{}
 }

 async function cancelActive(){
  if(!api||!api.cancel_download)return;
  try{await api.cancel_download();await pollOnce();notify('已取消当前下载')}catch{}
 }

 return {enqueue,pollOnce,toggleDrawer,wakeGame,clearAll,cancelActive,quietRefresh,isActive:()=>!!(lastStatus&&ACTIVE_STATES.has(lastStatus.state))};
})();

function requestDownload(keys,labelText){return DownloadQueue.enqueue(keys,labelText)}

// ========================= Download Center (#dlCenter) =========================
const DownloadCenter=(()=>{
 let opened=false,data=null,activeCat='art',statusFilter='all',searchQ='',bound=false,loadingData=false,lastQueueSig='';
 const selectedByCat={art:new Set(),tavern:new Set(),chara:new Set(),main:new Set(),event:new Set()};
 const expandedGroups=new Set();
 const queuedMap=new Map();

 const getSel=()=>selectedByCat[activeCat]||(selectedByCat[activeCat]=new Set());
 const currentCat=()=>data?.categories?.find(c=>c.id===activeCat)||data?.categories?.[0]||null;
 const isDownloadable=it=>it&&it.status!=='complete';
 const isCachedItem=it=>it&&(it.status==='complete'||it.status==='incomplete'||it.cached===true||it.hasArt===true);
 const itemTitle=it=>txt(it.title)+(it.num?' · '+(['','前篇','中篇','后篇'][it.num]||'第 '+it.num+' 段'):'');

 function effStatus(it){
  const qst=queuedMap.get(it.key);
  if(qst==='queued'||qst==='active')return 'queued';
  return it.status||'missing';
 }

 function statusLabel(it,isArt){
  const qst=queuedMap.get(it.key);
  if(qst==='active')return '下载中';
  if(qst==='queued')return '队列中';
  if(it.status==='complete')return isArt?'已缓存':'已下载';
  if(it.status==='incomplete')return '待补全';
  return '未下载';
 }

 function matchesItem(it,grp){
  if(statusFilter!=='all'&&it.status!==statusFilter)return false;
  const q=searchQ.toLowerCase().trim();
  if(!q)return true;
  return [grp.name,grp.jp,grp.id,it.title,it.key,it.artId,...(it.tags||[])].some(v=>(v||'').toLowerCase().includes(q));
 }

 function filteredGroups(cat){
  if(!cat)return [];
  const out=[];
  for(const grp of cat.groups||[]){
   const items=(grp.items||[]).filter(it=>matchesItem(it,grp));
   if(items.length)out.push({grp,items});
  }
  return out;
 }

 function renderHeaderAndTabs(){
  if(!data)return;
  const s=data.summary||{total:0,complete:0,incomplete:0,missing:0};
  $('dlCenterSummary').textContent=`总计 ${s.total} 项 · 已完整 ${s.complete} · 待补全 ${s.incomplete} · 未下载 ${s.missing}`;
  const tabs=$('dlCenterTabs');
  tabs.replaceChildren();
  for(const cat of data.categories||[]){
   const st=cat.stats||{total:0,complete:0,incomplete:0,missing:0};
   const need=(st.missing||0)+(st.incomplete||0);
   const b=button('dlTab'+(cat.id===activeCat?' on':''),'',()=>{
    if(activeCat===cat.id)return;
    activeCat=cat.id;
    renderHeaderAndTabs();renderToolbar();renderBody(true);
   });
   b.dataset.cat=cat.id;
   b.append(document.createTextNode(cat.label+' '));
   const badge=el('span','dlTabBadge '+(need>0?'hasMissing':'allDone'),`${st.complete}/${st.total}`);
   b.append(badge);
   tabs.append(b);
  }
 }

 function getCachedSelectedKeys(){
  if(!data)return [];
  const cachedSet=new Set();
  for(const cat of data.categories||[]){
   for(const grp of cat.groups||[]){
    for(const it of grp.items||[]){
     if(isCachedItem(it))cachedSet.add(it.key);
    }
   }
  }
  const out=[];
  for(const set of Object.values(selectedByCat)){
   for(const k of set){if(cachedSet.has(k))out.push(k)}
  }
  return [...new Set(out)];
 }

 function getDownloadableSelectedKeys(){
  if(!data)return [];
  const sel=getSel();
  if(!sel.size)return [];
  const cat=currentCat();
  const dlSet=new Set();
  for(const grp of cat?.groups||[]){
   for(const it of grp.items||[]){
    if(isDownloadable(it))dlSet.add(it.key);
   }
  }
  return [...sel].filter(k=>dlSet.has(k));
 }

 function getCategoryCachedKeys(){
  const cat=currentCat();
  if(!cat)return {id:'',label:'',keys:[]};
  const keys=[];
  for(const grp of cat.groups||[]){
   for(const it of grp.items||[]){
    if(isCachedItem(it))keys.push(it.key);
   }
  }
  return {id:cat.id,label:cat.label,keys:[...new Set(keys)]};
 }

 function renderToolbar(){
  for(const b of $('dlStatusFilters').querySelectorAll('button')){
   b.classList.toggle('on',b.dataset.st===statusFilter);
  }
  const sel=getSel();
  const artCat=data?.categories?.find(c=>c.id==='art');
  const artMissingKeys=[];
  if(artCat){
   for(const g of artCat.groups||[]){
    for(const it of g.items||[]){if(isDownloadable(it))artMissingKeys.push(it.key)}
   }
  }
  const oneClick=$('dlOneClickArt');
  if(activeCat==='art'&&artMissingKeys.length>0){
   oneClick.hidden=false;
   oneClick.textContent=`⬇ 一键补齐全部立绘 (${artMissingKeys.length})`;
   oneClick.onclick=()=>submitKeys(artMissingKeys,'全部未缓存立绘');
  }else{
   oneClick.hidden=true;
  }
  const cachedSel=getCachedSelectedKeys();
  const expBtn=$('dlExportSelected');
  expBtn.hidden=!cachedSel.length;
  if(cachedSel.length)expBtn.textContent=`打包已选 (${cachedSel.length})`;
  const dlSel=getDownloadableSelectedKeys();
  $('dlClearSel').disabled=sel.size===0;
  $('dlDownloadSelected').disabled=dlSel.length===0;
  $('dlDownloadSelected').textContent=`⬇ 下载已选 (${dlSel.length})`;
 }

 async function submitKeys(keys,label){
  const unique=[...new Set(keys.filter(Boolean))];
  if(!unique.length)return;
  await DownloadQueue.enqueue(unique,label);
  const sel=getSel();
  for(const k of unique)sel.delete(k);
  renderToolbar();
  renderBody(false);
 }

 function renderArtGrid(body,groups){
  const grid=el('div','dlArtGrid');
  const sel=getSel();
  for(const {grp,items} of groups){
   const it=items[0];
   if(!it)continue;
   const isSel=sel.has(it.key);
   const eff=effStatus(it);
   const card=el('div','dlArtCard'+(isSel?' selected':''));
   card.dataset.key=it.key;

   const top=el('div','dlArtTop');
   const cb=el('input');cb.type='checkbox';cb.checked=isSel;
   const toggleSel=()=>{
    if(sel.has(it.key))sel.delete(it.key);
    else sel.add(it.key);
    const now=sel.has(it.key);
    cb.checked=now;
    card.classList.toggle('selected',now);
    renderToolbar();
   };
   cb.onclick=ev=>{ev.stopPropagation();toggleSel()};

   const hasImg=!!(grp.avatar||it.artId);
   const ava=el('div','dlArtAva',hasImg?'':(grp.name||'?')[0]);
   if(grp.avatar)picture(ava,'avatar',grp.avatar,'normal',true);
   else if(it.artId)picture(ava,'art',it.artId,'normal',true);

   const info=el('div','dlArtInfo');
   info.append(el('div','dlArtName',grp.name),el('div','dlArtSub',grp.jp&&grp.jp!==grp.name?grp.jp:(it.artId||it.key.replace(/^art:/,''))));
   top.append(cb,ava,info);

   const foot=el('div','dlArtFoot');
   foot.append(el('span','dlStatus st-'+eff,statusLabel(it,true)));
   for(const tg of (it.tags||[]).filter(t=>t!=='未缓存').slice(0,2)){
    foot.append(el('span','dlTag',tg));
   }
   const canDl=eff!=='queued'&&(it.status!=='complete'||!it.hasDot||!it.hasAvatar);
   const btnText=eff==='queued'?'队列中':it.status!=='complete'?'⬇ 下载':canDl?'⬇ 补全':'✓ 已全';
   const dlBtn=button('dlItemBtn',btnText,ev=>{
    ev.stopPropagation();
    submitKeys([it.key],'角色立绘 · '+grp.name);
   });
   dlBtn.disabled=!canDl;
   foot.append(dlBtn);

   card.onclick=ev=>{if(!ev.target.closest('button,input'))toggleSel()};
   card.append(top,foot);
   grid.append(card);
  }
  body.append(grid);
 }

 function populateGroupItems(container,grp,items,syncGroupCheck){
  container.replaceChildren();
  const sel=getSel();
  for(const it of items){
   const isSel=sel.has(it.key);
   const eff=effStatus(it);
   const row=el('div','dlItemRow'+(isSel?' selected':''));
   row.dataset.key=it.key;

   const cb=el('input');cb.type='checkbox';cb.checked=isSel;
   const toggleItem=()=>{
    if(sel.has(it.key))sel.delete(it.key);
    else sel.add(it.key);
    const now=sel.has(it.key);
    cb.checked=now;
    row.classList.toggle('selected',now);
    syncGroupCheck();
    renderToolbar();
   };
   cb.onclick=ev=>{ev.stopPropagation();toggleItem()};

   const titleEl=el('span','dlItemTitle',itemTitle(it));
   titleEl.title=it.key;
   const tagsEl=el('div','dlItemTags');
   if(it.live)tagsEl.append(el('span','dlTag l2d',it.liveReady?'Live2D':'含 Live2D'));
   if(it.voiceTotal>0)tagsEl.append(el('span','dlTag voice',`语音 ${it.voiceHave}/${it.voiceTotal}`));
   if(it.zh>0)tagsEl.append(el('span','dlTag zh','汉化'));
   else if(it.zhOnline)tagsEl.append(el('span','dlTag zh','可补汉化'));

   const stEl=el('span','dlStatus st-'+eff,statusLabel(it,false));
   const canDl=eff!=='queued'&&isDownloadable(it);
   const btn=button('dlItemBtn',eff==='queued'?'…':canDl?'⬇':'✓',ev=>{
    ev.stopPropagation();
    submitKeys([it.key],grp.name+' · '+itemTitle(it));
   });
   btn.disabled=!canDl;
   btn.title=canDl?'加入下载队列':statusLabel(it,false);

   row.onclick=ev=>{if(!ev.target.closest('button,input'))toggleItem()};
   row.append(cb,titleEl,tagsEl,stEl,btn);
   container.append(row);
  }
 }

 function renderGroupList(body,groups){
  const list=el('div','dlGroupList');
  const sel=getSel();
  for(const {grp,items} of groups){
   const expKey=activeCat+':'+grp.id;
   let isOpen=expandedGroups.has(expKey);
   const dlableKeys=items.filter(isDownloadable).map(x=>x.key);
   const targetKeys=dlableKeys.length?dlableKeys:items.map(x=>x.key);

   const card=el('div','dlGroupCard'+(isOpen?' open':''));
   const head=el('div','dlGroupHead');
   const cb=el('input');cb.type='checkbox';
   const itemsBox=el('div','dlGroupItems');
   itemsBox.hidden=!isOpen;

   const syncGroupCheck=()=>{
    const allKeys=items.map(x=>x.key);
    const anyCnt=allKeys.filter(k=>sel.has(k)).length;
    const cnt=targetKeys.filter(k=>sel.has(k)).length;
    cb.checked=(targetKeys.length>0&&cnt===targetKeys.length)||(allKeys.length>0&&anyCnt===allKeys.length);
    cb.indeterminate=!cb.checked&&anyCnt>0;
    card.classList.toggle('selected',anyCnt>0);
   };
   syncGroupCheck();

   cb.onclick=ev=>{
    ev.stopPropagation();
    const allChecked=targetKeys.length>0&&targetKeys.every(k=>sel.has(k));
    if(allChecked){for(const k of targetKeys)sel.delete(k)}
    else{for(const k of targetKeys)sel.add(k)}
    syncGroupCheck();
    if(isOpen)populateGroupItems(itemsBox,grp,items,syncGroupCheck);
    renderToolbar();
   };

   head.append(cb);
   if(grp.avatar||activeCat==='tavern'||activeCat==='chara'){
    const ava=el('div','dlGroupAva',grp.avatar?'':(grp.name||'?')[0]);
    if(grp.avatar)picture(ava,'avatar',grp.avatar,'normal',true);
    head.append(ava);
   }

   const info=el('div','dlGroupInfo');
   const titleRow=el('div','dlGroupTitleRow');
   const grpNeed=(grp.missing||0)+(grp.incomplete||0);
   titleRow.append(
    el('span','dlGroupName',grp.name),
    el('span','dlGroupCount',`已完整 ${grp.complete} / 共 ${grp.total}`+(grpNeed>0?` · 待下载 ${grpNeed}`:' · 全部就绪'))
   );
   const prog=el('div','dlGroupProg');
   const fill=el('div','dlGroupProgFill');
   fill.style.width=(grp.total?Math.round(100*grp.complete/grp.total):0)+'%';
   prog.append(fill);
   info.append(titleRow,prog);
   head.append(info);

   if(dlableKeys.length>0){
    const dlGrpBtn=button('dlGroupDlBtn',`⬇ 下载本组 (${dlableKeys.length})`,ev=>{
     ev.stopPropagation();
     submitKeys(dlableKeys,grp.name);
    });
    head.append(dlGrpBtn);
   }

   const toggleBtn=button('dlGroupToggle',isOpen?'▴':'▾');
   const toggleExpand=()=>{
    isOpen=!isOpen;
    if(isOpen)expandedGroups.add(expKey);
    else expandedGroups.delete(expKey);
    card.classList.toggle('open',isOpen);
    toggleBtn.textContent=isOpen?'▴':'▾';
    itemsBox.hidden=!isOpen;
    if(isOpen&&!itemsBox.childElementCount){
     populateGroupItems(itemsBox,grp,items,syncGroupCheck);
    }
   };
   toggleBtn.onclick=ev=>{ev.stopPropagation();toggleExpand()};
   head.onclick=ev=>{if(!ev.target.closest('button,input'))toggleExpand()};
   head.append(toggleBtn);

   if(isOpen)populateGroupItems(itemsBox,grp,items,syncGroupCheck);
   card.append(head,itemsBox);
   list.append(card);
  }
  body.append(list);
 }

 function renderBody(resetScroll=false){
  const body=$('dlCenterBody');
  const prevTop=resetScroll?0:body.scrollTop;
  body.replaceChildren();
  const cat=currentCat();
  const groups=filteredGroups(cat);
  if(!groups.length){
   body.append(el('div','dlCenterEmpty','没有匹配的条目'));
   return;
  }
  if(activeCat==='art')renderArtGrid(body,groups);
  else renderGroupList(body,groups);
  body.scrollTop=prevTop;
 }

 function syncQueue(q){
  const sig=(q?.queue||[]).map(it=>it.key+':'+it.status).join('|');
  if(sig===lastQueueSig)return;
  lastQueueSig=sig;
  queuedMap.clear();
  for(const it of q?.queue||[]){
   if(it&&it.key)queuedMap.set(it.key,it.status);
  }
  if(opened&&data)renderBody(false);
 }

 async function refresh(silent=false){
  if(loadingData||!api||!api.download_center)return;
  loadingData=true;
  const btn=$('dlCenterRefresh');
  if(btn)btn.disabled=true;
  try{
   data=await api.download_center();
   if(opened){
    renderHeaderAndTabs();
    renderToolbar();
    renderBody(false);
   }
   if(!silent)notify('已刷新下载中心状态');
  }catch(err){
   console.error('download_center failed',err);
   if(!silent)notify('加载下载中心失败');
  }finally{
   loadingData=false;
   if(btn)btn.disabled=false;
  }
 }

 function bindEvents(){
  if(bound)return;
  bound=true;
  $('dlCenterBack').onclick=close;
  $('dlGameFolder').onclick=async()=>{
   if(scanning||loadingData)return;
   const btn=$('dlGameFolder');
   btn.disabled=true;
   try{
    const res=await api.pick_game_folder();
    if(!res)return;
    if(res.ok){
     for(const sel of Object.values(selectedByCat))sel.clear();
     await sync(true);
     await refresh(true);
     await DownloadQueue.pollOnce();
    }
    notify(res.message);
   }catch(err){console.error(err);notify('切换游戏目录失败，请重新选择。')}
   finally{btn.disabled=false}
  };
  $('dlCenterWake').onclick=()=>DownloadQueue.wakeGame();
  $('dlCenterOpenQueue').onclick=()=>DownloadQueue.toggleDrawer();
  $('dlCenterPackBtn').onclick=()=>PackManager.open(db?.standaloneMode&&!(db?.cachedTotal>0)?'import':'export');
  $('dlExportSelected').onclick=()=>PackManager.open('export','selected');
  $('dlCenterRefresh').onclick=()=>refresh(false);
  $('dlCenterSearch').oninput=()=>{searchQ=$('dlCenterSearch').value;renderBody(true)};
  $('dlCenterSearchClear').onclick=()=>{searchQ='';$('dlCenterSearch').value='';renderBody(true);$('dlCenterSearch').focus()};
  for(const b of $('dlStatusFilters').querySelectorAll('button')){
   b.onclick=()=>{
    statusFilter=b.dataset.st||'all';
    renderToolbar();renderBody(true);
   };
  }
  $('dlSelectAllMissing').onclick=()=>{
   const cat=currentCat();
   const sel=getSel();
   let added=0;
   for(const {items} of filteredGroups(cat)){
    for(const it of items){
     if(isDownloadable(it)&&!sel.has(it.key)){sel.add(it.key);added++}
    }
   }
   renderToolbar();renderBody(false);
   if(added)notify(`已选中 ${added} 项待下载内容`);
  };
  $('dlSelectAllCached').onclick=()=>{
   const cat=currentCat();
   const sel=getSel();
   let added=0,total=0;
   for(const {items} of filteredGroups(cat)){
    for(const it of items){
     if(isCachedItem(it)){total++;if(!sel.has(it.key)){sel.add(it.key);added++}}
    }
   }
   renderToolbar();renderBody(false);
   if(added)notify(`已选中 ${added} 项已下载内容`);
   else if(total)notify(`当前筛选下 ${total} 项已下载内容均已选中`);
   else notify('当前筛选下暂无已下载内容');
  };
  $('dlClearSel').onclick=()=>{
   getSel().clear();
   renderToolbar();renderBody(false);
  };
  $('dlDownloadSelected').onclick=()=>{
   const keys=getDownloadableSelectedKeys();
   if(!keys.length)return;
   const cat=currentCat();
   submitKeys(keys,(cat?.label||'已选')+' ('+keys.length+' 项)');
  };
 }

 async function open(initialCat=''){
  bindEvents();
  if(initialCat)activeCat=initialCat;
  opened=true;
  $('dlCenter').hidden=false;
  if(!data){
   $('dlCenterBody').replaceChildren(el('div','dlCenterEmpty','正在扫描下载中心数据…'));
  }
  await refresh(true);
  DownloadQueue.pollOnce();
 }

 function close(){
  opened=false;
  $('dlCenter').hidden=true;
 }

 function invalidate(){data=null}

 return {open,close,refresh,syncQueue,invalidate,getCachedSelectedKeys,getCategoryCachedKeys,isOpen:()=>opened};
})();

// ========================= Standalone Resource Pack Manager (.dabpack) =========================
const PackManager=(()=>{
 let opened=false,activeTab='export',scope='all',splitMb=0,estToken=0,pollTimer=null,splitTimer=0,bound=false,runningOp=false;
 const SPLIT_PRESETS=new Set([0,200,500,1024,2048]);

 function fmtBytes(b){
  const n=Number(b)||0;
  if(n>=1073741824)return (n/1073741824).toFixed(2)+' GB';
  if(n>=1048576)return (n/1048576).toFixed(1)+' MB';
  if(n>=1024)return Math.round(n/1024)+' KB';
  return n+' B';
 }

 function getOptions(){
  return {
   include_trans:$('packOptTrans').checked,
   include_master:$('packOptMaster').checked,
   include_cubism:$('packOptCubism').checked,
   split_mb:splitMb
  };
 }

 function getTargetKeys(){
  if(scope==='selected'){
   const keys=DownloadCenter.getCachedSelectedKeys();
   return keys.length?keys:[];
  }
  if(scope==='category'){
   const info=DownloadCenter.getCategoryCachedKeys();
   return info.keys.length?info.keys:[];
  }
  return null;
 }

 function setTab(t){
  activeTab=t==='import'?'import':'export';
  for(const b of $('packTabs').querySelectorAll('button')){
   b.classList.toggle('on',b.dataset.ptab===activeTab);
  }
  $('packExportPane').hidden=activeTab!=='export';
  $('packImportPane').hidden=activeTab!=='import';
  if(activeTab==='export'){updateScopeUI();updateSplitUI();refreshEstimate()}
  else refreshInstalled();
 }

 function updateScopeUI(){
  const catInfo=DownloadCenter.getCategoryCachedKeys();
  const selKeys=DownloadCenter.getCachedSelectedKeys();
  const catBtn=$('packScope').querySelector('[data-scope="category"]');
  const selBtn=$('packScope').querySelector('[data-scope="selected"]');
  if(catBtn){
   catBtn.textContent=catInfo.label?`当前分类·${catInfo.label} (${catInfo.keys.length})`:`当前分类已下载 (${catInfo.keys.length})`;
   catBtn.disabled=catInfo.keys.length===0;
  }
  if(selBtn){
   selBtn.textContent=`已勾选内容 (${selKeys.length})`;
   selBtn.disabled=selKeys.length===0;
  }
  if(scope==='selected'&&!selKeys.length)scope='all';
  if(scope==='category'&&!catInfo.keys.length)scope='all';
  for(const b of $('packScope').querySelectorAll('button')){
   b.classList.toggle('on',b.dataset.scope===scope);
  }
 }

 function updateSplitUI(){
  const isCustom=splitMb>0&&!SPLIT_PRESETS.has(splitMb);
  for(const b of $('packSplitBtns').querySelectorAll('button')){
   const v=Number(b.dataset.split)||0;
   b.classList.toggle('on',!isCustom&&v===splitMb);
  }
  $('packSplitCustomWrap').classList.toggle('on',isCustom);
 }

 async function refreshEstimate(){
  if(!api||!api.pack_estimate)return;
  const tok=++estToken;
  const estEl=$('packEstText');
  const keys=getTargetKeys();
  if((scope==='selected'||scope==='category')&&(!keys||!keys.length)){
   estEl.textContent=scope==='selected'?'请先在下载中心勾选已缓存的剧情或立绘。':'当前分类暂无已缓存的资源。';
   $('packStartExport').disabled=true;
   return;
  }
  estEl.textContent='正在估算资源包体积…';
  try{
   const st=await api.pack_estimate(keys,getOptions());
   if(tok!==estToken)return;
   const hasAny=st&&((st.bundleCount||0)>0||(st.masterCount||0)>0||(st.transCount||0)>0);
   if(!hasAny){
    estEl.textContent='当前范围暂无可打包的已缓存资源。';
    $('packStartExport').disabled=true;
   }else{
    const parts=['预计体积：'+fmtBytes(st.totalBytes)];
    if((st.splitMb||0)>0){
     const np=st.estimatedParts||1;
     parts.push(np>1?`将分为 ${np} 个分包（每包 ≤ ${st.splitMb} MB）`:`单包即可容纳（≤ ${st.splitMb} MB）`);
    }
    parts.push(
     '剧情 '+(st.storyCount||0)+' 段',
     'Live2D '+(st.l2dCount||0),
     '语音/音效 '+(st.soundCount||0),
     '立绘 '+(st.artCount||0),
     '背景 '+(st.bgCount||0)
    );
    if(st.transCount)parts.push('汉化 '+st.transCount);
    if(st.hasCubism)parts.push('含 Live2D 核心库');
    estEl.textContent=parts.join(' · ');
    $('packStartExport').disabled=runningOp;
   }
  }catch(err){
   console.error('pack_estimate failed',err);
   if(tok===estToken){estEl.textContent='估算失败，请稍后重试。';$('packStartExport').disabled=true}
  }
 }

 async function refreshInstalled(){
  if(!api||!api.pack_list)return;
  const host=$('packInstalledList');
  try{
   const list=await api.pack_list()||[];
   $('packInstalledCount').textContent=list.length+' 个';
   host.replaceChildren();
   if(!list.length){
    host.append(el('div','packEmpty','尚未导入任何资源包'));
    return;
   }
   for(const p of list){
    const row=el('div','packRow');
    const info=el('div','packRowInfo');
    info.append(el('div','packRowTitle',p.title||p.sourceFile||p.id));
    const meta=el('div','packRowMeta');
    const st=p.stats||{};
    meta.append(
     el('span','','剧情 '+(st.storyCount??p.stories?.length??0)),
     el('span','','立绘 '+(st.artCount??p.arts?.length??0)),
     el('span','',fmtBytes(p.packSize||st.totalBytes||0))
    );
    const dt=(p.createdAt||p.installedAt||'').slice(0,10);
    if(dt)meta.append(el('span','',dt));
    info.append(meta);
    const rmBtn=button('danger','移除',async()=>{
     rmBtn.disabled=true;
     try{
      const r=await api.pack_remove(p.id);
      if(r&&r.ok){
       notify('已移除资源包：'+(p.title||p.id));
       await refreshInstalled();
       await DownloadQueue.quietRefresh();
      }else{
       notify('移除资源包失败');
       rmBtn.disabled=false;
      }
     }catch{notify('移除资源包失败');rmBtn.disabled=false}
    });
    row.append(info,rmBtn);
    host.append(row);
   }
  }catch(err){
   console.error('pack_list failed',err);
   host.replaceChildren(el('div','packEmpty','读取已载入资源包失败'));
  }
 }

 function applyOpStatus(st){
  if(!st)return;
  const isRun=st.state==='running';
  runningOp=isRun;
  const pct=Math.max(0,Math.min(100,Math.round((st.percent||0)*100)));

  if(st.op==='export'){
   $('packProgWrap').hidden=st.state==='idle';
   $('packProgFill').style.width=pct+'%';
   $('packProgText').textContent=(st.message||'打包中…')+(isRun?' ('+pct+'%)':'');
  }else if(st.op==='import'){
   $('packImportProgWrap').hidden=st.state==='idle';
   $('packImportProgFill').style.width=pct+'%';
   $('packImportProgText').textContent=(st.message||'导入中…')+(isRun?' ('+pct+'%)':'');
  }

  $('packStartExport').disabled=isRun;
  $('packPickImport').disabled=isRun;
  $('packCancelOp').hidden=!isRun;

  if(!isRun&&pollTimer){
   clearInterval(pollTimer);pollTimer=null;
   if(st.state==='done'){
    if(st.op==='export'&&st.result?.partCount>1){
     notify(`分包导出完成：共 ${st.result.partCount} 个分包`+(st.result.dir?'，保存在 '+st.result.dir:''));
    }else{
     notify(st.message||(st.op==='export'?'资源包导出完成！':'资源包导入完成！'));
    }
    if(st.needsRefresh){
     api.pack_op_ack().catch(()=>{});
     refreshInstalled();
     DownloadQueue.quietRefresh();
    }
   }else if(st.state==='cancelled'){
    notify(st.message||'已取消操作');
   }else if(st.state==='error'){
    notify(st.error||st.message||'资源包操作失败');
   }
  }
 }

 async function pollOnce(){
  if(!api||!api.pack_op_status)return;
  try{applyOpStatus(await api.pack_op_status())}catch{}
 }

 function startPolling(){
  if(pollTimer)return;
  pollTimer=setInterval(pollOnce,350);
 }

 async function startExport(){
  if(runningOp||!api||!api.pick_save_pack||!api.pack_export_start)return;
  const catInfo=DownloadCenter.getCategoryCachedKeys();
  const defTitle=scope==='selected'?'深渊剧场精选包':scope==='category'&&catInfo.label?'深渊剧场_'+catInfo.label:'深渊剧场完整资源包';
  const rawTitle=($('packTitleInput').value||'').trim()||defTitle;
  const safeName=rawTitle.replace(/[\\/:*?"<>|]+/g,'_').slice(0,48)||'dotabyss_pack';
  try{
   const dest=await api.pick_save_pack(safeName+'.dabpack');
   if(!dest)return;
   const r=await api.pack_export_start(dest,getTargetKeys(),rawTitle,getOptions());
   if(r&&r.ok){
    $('packProgWrap').hidden=false;$('packProgFill').style.width='0%';$('packProgText').textContent='正在准备打包…';
    startPolling();await pollOnce();
   }else{
    notify(r?.error||'未能启动导出');
   }
  }catch(err){console.error(err);notify('启动导出失败')}
 }

 async function startImport(){
  if(runningOp||!api||!api.pick_open_pack||!api.pack_import_start)return;
  try{
   const picked=await api.pick_open_pack();
   const paths=Array.isArray(picked)?picked.filter(Boolean):(picked?[picked]:[]);
   if(!paths.length)return;
   const r=await api.pack_import_start(paths);
   if(r&&r.ok){
    $('packImportProgWrap').hidden=false;$('packImportProgFill').style.width='0%';
    $('packImportProgText').textContent=paths.length>1?`正在校验并批量导入 ${paths.length} 个分包…`:'正在校验并导入资源包…';
    startPolling();await pollOnce();
   }else{
    notify(r?.error||'未能启动导入');
   }
  }catch(err){console.error(err);notify('启动导入失败')}
 }

 function bindEvents(){
  if(bound)return;
  bound=true;
  $('packClose').onclick=close;
  $('packModal').onclick=e=>{if(e.target===$('packModal'))close()};
  for(const b of $('packTabs').querySelectorAll('button')){
   b.onclick=()=>setTab(b.dataset.ptab);
  }
  for(const b of $('packScope').querySelectorAll('button')){
   b.onclick=()=>{
    if(b.disabled)return;
    const sc=b.dataset.scope;
    scope=(sc==='selected'||sc==='category')?sc:'all';
    updateScopeUI();refreshEstimate();
   };
  }
  for(const b of $('packSplitBtns').querySelectorAll('button')){
   b.onclick=()=>{
    splitMb=Math.max(0,Number(b.dataset.split)||0);
    $('packSplitCustom').value='';
    updateSplitUI();refreshEstimate();
   };
  }
  $('packSplitCustom').oninput=()=>{
   clearTimeout(splitTimer);
   splitTimer=setTimeout(()=>{
    const raw=Math.round(Number($('packSplitCustom').value)||0);
    splitMb=raw>0?Math.max(5,Math.min(10240,raw)):0;
    updateSplitUI();refreshEstimate();
   },180);
  };
  for(const id of ['packOptTrans','packOptMaster','packOptCubism']){
   $(id).onchange=()=>refreshEstimate();
  }
  $('packStartExport').onclick=startExport;
  $('packPickImport').onclick=startImport;
  $('packCancelOp').onclick=()=>{if(api&&api.pack_op_cancel)api.pack_op_cancel().catch(()=>{})};
 }

 async function open(initialTab='export',presetScope=null){
  bindEvents();
  const badge=$('packEnvBadge');
  if(db?.standaloneMode){
   badge.textContent='独立模式 (资源包)';badge.className='standalone';
  }else{
   badge.textContent='本机游戏模式';badge.className='game';
  }
  if(presetScope==='selected'||presetScope==='category'||presetScope==='all')scope=presetScope;
  opened=true;
  $('packModal').hidden=false;
  setTab(initialTab);
  await pollOnce();
  if(runningOp)startPolling();
 }

 function close(){
  opened=false;
  $('packModal').hidden=true;
 }

 return {open,close,refreshInstalled,refreshEstimate,isOpen:()=>opened};
})();

async function nativePlay(e,b){
 b.disabled=true;
 try{
  const status=await api.native(e.key);
  notify(({offline:'请先正常启动游戏，在主页停留几秒后再点「原生」。',busy:'请先回到游戏主页，等场景加载完成。',timeout:'游戏没有响应，请确认游戏窗口仍在运行。',missing:'游戏主数据找不到本段，请使用离线播放。',requested:'已发送播放请求，请切换至游戏窗口。'})[status]||'游戏未能开始播放，请使用离线阅读。');
 }catch{notify('无法连接游戏，请稍后重试。')}finally{b.disabled=false}
}

const langs={cn:'中文优先',jp:'原文',both:'双语'};
function content(p){return txt(state.lang==='jp'?p.jp:p.cn||p.jp)}

function flashFade(fade){
 if(!fade)return;
 const [color,dur]=fade,ov=$('fadeOverlay');
 ov.style.transition='none';
 ov.style.background=color==='white'?'#fff':'#000';
 ov.style.opacity='1';
 void ov.offsetWidth;
 ov.style.transition=`opacity ${dur}s ease`;
 ov.style.opacity='0';
}

async function paint(seeked=false){
 clearBeatTimers();
 clearTimeout(timer);
 Typewriter.stop();
 const p=pages[idx],g=groupOf(current);
 const isStepNext=!seeked&&prevIdx===idx-1;
 prevIdx=idx;

 $('speaker').textContent=txt(state.lang==='jp'?p.name:p.zh);
 $('speaker').hidden=!p.name;
 $('reader').classList.toggle('adult-ui',!!(p.adultUi||p.l2d));
 $('caption').classList.toggle('narration',!p.name);
 $('caption').classList.toggle('center',!!p.center);
 const mainText=content(p);
 const origText=state.lang==='both'&&p.cn?txt(p.jp):'';
 $('counter').textContent=(idx+1)+' / '+pages.length;$('position').value=idx;
 $('prev').disabled=!idx;$('next').textContent=idx===pages.length-1?'读完 ›':'下句 ›';
 $('lang').textContent=langs[state.lang];$('speed').textContent=state.speed+' 秒';
 syncTextSpeedBtn();
 $('replayVoice').hidden=!p.voice;
 $('muteBtn').textContent=state.muted?'🔇':'🔊';
 $('muteBtn').classList.toggle('on',!!state.muted);

 if(p.fade&&!seeked)flashFade(p.fade);
 FxLayer.apply(p.fx,seeked);

 // Background & Live2D / 2D Stage
 if(p.l2d){
  $('scene').classList.add('l2d-active');
  $('stage').replaceChildren();
  picture($('back'),'bg',p.bg||'');
  const opened=await Live2DStage.open(p.l2d);
  if(opened){
   if(!isStepNext){
    await Live2DStage.resetTo(p.scene||'scene01_loop',p.pose||[],!p.sceneChange);
   }
   if(p.motions){
    for(const [mot,delay] of p.motions){
     if(delay<=0){
      if(isStepNext||p.sceneChange)Live2DStage.trigger(mot);
     }else{
      beatTimers.push(setTimeout(()=>Live2DStage.trigger(mot),delay*1000));
     }
    }
   }
  }
 }else{
  Live2DStage.close();
  $('scene').classList.remove('l2d-active');
  picture($('back'),'bg',p.bg||current.bg||g.bg||db.backdrops[1]);
  let actors=(p.cast||[]).filter(a=>a&&a.id);
  if(!actors.length&&current.live&&(g.hero||g.avatar))actors=[{kind:g.hero?'art':'avatar',id:g.hero||g.avatar,face:'normal',x:50,scale:1,active:true}];
  let stage=$('stage'),focus=actors.some(x=>x.active);
  while(stage.children.length>actors.length)stage.lastChild.remove();
  actors.forEach((a,i)=>{
   const host=stage.children[i]||el('div');
   if(!host.parentNode)stage.append(host);
   if(host.dataset.actor!==a.kind+':'+a.id){
    host.replaceChildren();
    host.dataset.actor=a.kind+':'+a.id;
   }
   picture(host,a.kind,a.id,a.face);
   let img=host.querySelector('img');
   if(!img)return;
   img.className=a.kind+(focus&&!a.active?' dim':'');
   img.actor={...a,x:actors.length>1&&actors.every(x=>x.x===50)?100*(i+1)/(actors.length+1):a.x};
   positionActor(img);
   img.style.zIndex=a.active?2:1;
  });
 }

 $('standControls').hidden=!!p.l2d||!$('stage').querySelector('img.art');
 // Audio channels: BGM, BGV, SE, Voice
 AudioEngine.setBgm(p.bgm||'');
 AudioEngine.setBgv(p.bgv||'');
 if(p.se){
  for(const [cue,delay] of p.se){
   if(delay<=0)AudioEngine.playSe(cue,1.0);
   else beatTimers.push(setTimeout(()=>AudioEngine.playSe(cue,1.0),delay*1000));
  }
 }
 // Prefetch next line's voice for zero-latency playback
 if(idx+1<pages.length&&pages[idx+1].voice)AudioEngine.prefetchVoice(pages[idx+1].voice);

 state.read[current.key]={i:idx,t:Date.now(),done:false};save();
 $('auto').classList.toggle('on',auto);$('auto').textContent=auto?'暂停':'自动';
 const myTok=++lineAutoToken;
 lineTypingDone=false;lineVoiceDone=false;lineVoicePlayed=false;
 const tryAutoAdvance=()=>{
  if(!auto||!current||lineAutoToken!==myTok||!lineTypingDone||!lineVoiceDone)return;
  clearTimeout(timer);
  timer=setTimeout(()=>move(1),lineVoicePlayed?Math.max(1100,state.speed*320):state.speed*1000);
 };

 Typewriter.start(mainText,origText,()=>{
  if(lineAutoToken!==myTok)return;
  lineTypingDone=true;
  tryAutoAdvance();
 });

 if(p.voice){
  AudioEngine.playVoice(p.voice,(played)=>{
   if(lineAutoToken!==myTok)return;
   lineVoicePlayed=!!played;lineVoiceDone=true;
   tryAutoAdvance();
  });
 }else{
  if(seeked||state.voiceInterruption)AudioEngine.stopVoice();
  if(AudioEngine.isVoicePlaying()){
   AudioEngine.onVoiceFinish(()=>{
    if(lineAutoToken!==myTok)return;
    lineVoicePlayed=true;lineVoiceDone=true;
    tryAutoAdvance();
   });
  }else{
   lineVoiceDone=true;
   tryAutoAdvance();
  }
 }
}

function schedule(){
 clearTimeout(timer);
 $('auto').classList.toggle('on',auto);$('auto').textContent=auto?'暂停':'自动';
 if(auto&&!Typewriter.isTyping()&&!AudioEngine.isVoicePlaying()){
  timer=setTimeout(()=>move(1),state.speed*1000);
 }
}

function advanceOrFinish(){
 if(!current||loading)return;
 if(Typewriter.isTyping()){Typewriter.finish();return}
 move(1);
}

async function start(e,restart=false,follow=false){
 if(!e||loading)return;
 loading=true;
 AudioEngine.ensure();
 try{
  const result=await api.play(e.key);
  if(!result.length)throw Error();
  if(!follow){queue=visible.filter(x=>x.cached);auto=false}
  current=e;pages=result;prevIdx=-1;
  idx=restart||state.read[e.key]?.done?0:Math.min(state.read[e.key]?.i||0,pages.length-1);
  view2d.zoom=1.0;view2d.panX=0;view2d.panY=0;apply2dView();
  Live2DStage.setPan(0,0);
  setPanMode(false);
  $('dlQueuePop').hidden=true;
  $('reader').hidden=false;$('reader').classList.remove('clean','panning');$('history').hidden=true;
  $('chapter').textContent=groupOf(e).name+'　/　'+title(e);
  $('position').max=pages.length-1;
  await paint(true);
  syncZoomSliderUI();
  if(e.live&&!e.liveReady)notify('本段 Live2D 模型尚未缓存，当前以静态立绘播放；在游戏里打开过后再点「同步」即可启用 Live2D。');
 }catch(err){console.error(err);notify('本段未能载入，请同步资源后重试。');auto=false;schedule()}
 finally{loading=false}
}

function move(by){
 if(!current||loading)return;
 if(idx+by>=pages.length){
  const next=queue[queue.indexOf(current)+1];
  state.read[current.key].done=true;save();clearTimeout(timer);clearBeatTimers();AudioEngine.stopVoice();
  if(next&&state.chain){start(next,true,true);return}
  auto=false;schedule();$('reader').classList.remove('clean');
  $('continue').hidden=!next;$('upnext').textContent=next?'接下来：'+title(next):'已经是列表的最后一段。';
  $('finish').showModal();
  $('continue').onclick=()=>{$('finish').close();start(next,true,true)};
  return;
 }
 const target=Math.max(0,idx+by);
 const seeked=by!==1;
 idx=target;paint(seeked);
}

function leave(){
 auto=false;clearTimeout(timer);clearBeatTimers();Typewriter.stop();lineAutoToken++;
 setPanMode(false);
 AudioEngine.stopAll();Live2DStage.close();FxLayer.clear();$('scene').classList.remove('l2d-active');
 view2d.zoom=1.0;view2d.panX=0;view2d.panY=0;apply2dView();
 $('reader').classList.remove('adult-ui','hud-top','hud-bottom','hud-pop','pan-mode','panning');$('caption').classList.remove('narration','center','typing');
 $('volPop').hidden=true;$('sizePop').hidden=true;$('volBtn').classList.remove('on');$('sizeBtn').classList.remove('on');
 $('finish').close();$('reader').hidden=true;$('history').hidden=true;
 current=null;pages=[];prevIdx=-1;$('stage').replaceChildren();$('back').replaceChildren();
 api.library(false).then(fresh=>{db=fresh;updateHeaderStats();const pos=$('entries').scrollTop;render();$('entries').scrollTop=pos;DownloadQueue.pollOnce()}).catch(()=>{const pos=$('entries').scrollTop;render();$('entries').scrollTop=pos});
}

function historyPanel(){
 if(!$('history').hidden){$('history').hidden=true;return}
 auto=false;schedule();$('history').hidden=false;
 const lines=$('lines');lines.replaceChildren();
 pages.forEach((p,i)=>{
  let b=button(i===idx?'on':'',content(p),()=>{idx=i;$('history').hidden=true;paint(true)});
  b.prepend(el('small','',(i+1)+'　'+txt(state.lang==='jp'?p.name:p.zh)+(p.voice?'　🔊':'')));lines.append(b);
 });
 lines.children[idx].scrollIntoView({block:'center'});
}

function bind(){
 for(let b of document.querySelectorAll('nav button'))b.onclick=()=>{
  group=tab===b.dataset.tab?group:'';tab=b.dataset.tab;filter='';query='';render();
 };
 $('search').oninput=()=>{query=$('search').value.toLowerCase().trim();filter='';render()};
 $('clear').onclick=()=>{query='';render();$('search').focus()};
 $('cnOnly').onchange=()=>{state.cnOnly=$('cnOnly').checked;save();render()};
 $('showUncached').onchange=()=>{state.showUncached=$('showUncached').checked;save();render()};
 $('openStudio').onclick=()=>SpriteStudio.open(tab==='cast'&&group&&group!=='all'?group:'');
 $('openDlCenter').onclick=()=>DownloadCenter.open();
 $('loaderImportPack').onclick=()=>{$('loader').hidden=true;PackManager.open('import')};
 $('dlCancel').onclick=e=>{e.stopPropagation();DownloadQueue.cancelActive()};
 $('dlBar').onclick=e=>{if(!e.target.closest('button'))DownloadQueue.toggleDrawer()};
 $('dlQueueBtn').onclick=()=>DownloadQueue.toggleDrawer();
 $('dlQueueClose').onclick=()=>DownloadQueue.toggleDrawer(false);
 $('dlLaunchGame').onclick=()=>DownloadQueue.wakeGame();
 $('dlClearQueue').onclick=()=>DownloadQueue.clearAll();
 $('dlCancelQueue').onclick=()=>DownloadQueue.cancelActive();
 $('settings').onclick=()=>{
  $('language').value=state.lang;$('size').value=state.size;$('textSpeed').value=state.textSpeed||'normal';$('interval').value=state.speed;$('chain').checked=state.chain;
  $('atmosphere').checked=state.atmosphere!==false;
  $('dynamicMosaic').checked=!!state.dynamicMosaic;$('voiceInterruption').checked=!!state.voiceInterruption;
  $('volVoice').value=state.volVoice??100;$('volBgv').value=state.volBgv??55;$('volBgm').value=state.volBgm??35;$('volSe').value=state.volSe??65;
  $('prefs').showModal();
 };
 for(const [id,key] of [['volVoice','volVoice'],['volBgv','volBgv'],['volBgm','volBgm'],['volSe','volSe']]){
  $(id).oninput=()=>{state[key]=+$(id).value;AudioEngine.applyVolumes()};
 }
 $('done').onclick=()=>{
  state.lang=$('language').value;state.size=+$('size').value;state.textSpeed=$('textSpeed').value||'normal';state.speed=+$('interval').value;state.chain=$('chain').checked;
  state.atmosphere=$('atmosphere').checked;
  state.dynamicMosaic=$('dynamicMosaic').checked;state.voiceInterruption=$('voiceInterruption').checked;
  state.volVoice=+$('volVoice').value;state.volBgv=+$('volBgv').value;state.volBgm=+$('volBgm').value;state.volSe=+$('volSe').value;
  document.body.style.setProperty('--size',state.size+'px');syncTextSpeedBtn();AudioEngine.applyVolumes();updateHeaderStats();save();$('prefs').close();
 };
 $('syncTrans').onclick=async()=>{
  if(scanning)return;
  scanning=true;$('syncTrans').disabled=true;$('refresh').disabled=true;$('loader').hidden=false;
  const check=setInterval(async()=>{$('progress').textContent=await api.progress()||'正在拉取 AbyssMod 汉化…'},350);
  try{
   const res=await api.sync_translations();
   db=await api.library(false);
   updateHeaderStats();render();$('loader').hidden=true;
   notify(res.fetched?'已补全 '+res.fetched+' 段 AbyssMod 汉化，现共 '+db.translated+' 段有汉化！':'未能拉取到新的汉化，请检查网络或 AbyssMod.cfg 中的 CDN 配置。');
  }catch(err){console.error(err);$('loader').hidden=true;notify('补全汉化失败，请检查网络连接。')}
  finally{clearInterval(check);scanning=false;$('syncTrans').disabled=false;$('refresh').disabled=false}
 };
 $('reader').addEventListener('wheel',e=>{
  if(!current)return;
  if(!panMode&&!e.ctrlKey)return;
  e.preventDefault();
  const next=setSceneZoom(getSceneZoom()*(e.deltaY<0?1.08:1/1.08));
  notify((Live2DStage.activeId()?'Live2D 缩放：':'画面缩放：')+Math.round(next*100)+'%');
 },{passive:false});
 $('reader').addEventListener('contextmenu',e=>{
  if(!current||!panMode)return;
  e.preventDefault();
  setPanMode(false);
  notify('已退出拖动模式');
 });
 $('refresh').onclick=$('retry').onclick=()=>sync(true);
 $('backBtn').onclick=$('return').onclick=leave;
 $('again').onclick=()=>{$('finish').close();start(current,true)};
 $('prev').onclick=()=>move(-1);$('next').onclick=advanceOrFinish;
 $('position').oninput=()=>{idx=+$('position').value;paint(true)};
 $('auto').onclick=()=>{auto=!auto;schedule()};
 $('speed').onclick=()=>{state.speed=({2:4,4:6,6:9,9:2})[state.speed];$('speed').textContent=state.speed+' 秒';save();schedule()};
 $('textSpeedBtn').onclick=()=>{
  const cur=state.textSpeed||'normal';
  state.textSpeed=TEXT_SPEED_ORDER[(TEXT_SPEED_ORDER.indexOf(cur)+1)%TEXT_SPEED_ORDER.length];
  syncTextSpeedBtn();save();
  if(state.textSpeed==='instant'&&Typewriter.isTyping())Typewriter.finish();
  notify('字幕显现速度：'+TEXT_SPEEDS[state.textSpeed].label);
 };
 $('lang').onclick=()=>{state.lang=({cn:'jp',jp:'both',both:'cn'})[state.lang];save();
  Typewriter.stop();
  const p=pages[idx];$('speaker').textContent=txt(state.lang==='jp'?p.name:p.zh);$('line').textContent=content(p);
  $('original').textContent=state.lang==='both'&&p.cn?txt(p.jp):'';$('original').hidden=!$('original').textContent;
  $('lang').textContent=langs[state.lang];
 };
 $('replayVoice').onclick=()=>{const p=pages[idx];if(p&&p.voice)AudioEngine.playVoice(p.voice)};
 const syncVolUI=()=>{
  const muted=!!state.muted;
  $('muteBtn').textContent=muted?'🔇':'🔊';
  $('muteBtn').classList.toggle('on',muted);
  $('volPopMute').textContent=muted?'取消静音':'静音';
  $('volPopMute').classList.toggle('on',muted);
  for(const [qid,vid,key,def] of [['qVolVoice','qVolVoiceVal','volVoice',100],['qVolBgv','qVolBgvVal','volBgv',55],['qVolBgm','qVolBgmVal','volBgm',35],['qVolSe','qVolSeVal','volSe',65]]){
   const v=state[key]??def;$(qid).value=v;$(vid).textContent=v+'%';
  }
 };
 const closeHudPops=()=>{
  $('volPop').hidden=true;$('sizePop').hidden=true;
  $('volBtn').classList.remove('on');$('sizeBtn').classList.remove('on');
  $('reader').classList.remove('hud-pop');
 };
 const toggleMute=()=>{state.muted=!state.muted;AudioEngine.applyVolumes();syncVolUI();save()};
 $('muteBtn').onclick=toggleMute;
 $('volPopMute').onclick=toggleMute;
 $('volBtn').onclick=e=>{
  e.stopPropagation();
  const open=$('volPop').hidden;
  closeHudPops();
  if(open){syncVolUI();$('volPop').hidden=false;$('volBtn').classList.add('on');$('reader').classList.add('hud-pop')}
 };
 for(const [qid,vid,key] of [['qVolVoice','qVolVoiceVal','volVoice'],['qVolBgv','qVolBgvVal','volBgv'],['qVolBgm','qVolBgmVal','volBgm'],['qVolSe','qVolSeVal','volSe']]){
  $(qid).oninput=()=>{
   const v=+$(qid).value;state[key]=v;$(vid).textContent=v+'%';
   if(state.muted&&v>0){state.muted=false}
   AudioEngine.applyVolumes();syncVolUI();
  };
  $(qid).onchange=()=>save();
 }

 const refreshSizePop=async()=>{
  syncZoomSliderUI();
  $('l2dZoomWrap').hidden=false;
  if(api&&api.get_window_info){
   try{
    const info=await api.get_window_info();
    $('winCurSize').textContent=info.clientW+' × '+info.clientH;
    $('customW').value=info.clientW;$('customH').value=info.clientH;
    $('matchGameSize').textContent='与游戏内一致 ('+info.gameW+'×'+info.gameH+')';
    $('matchGameSize').dataset.w=info.gameW;$('matchGameSize').dataset.h=info.gameH;
   }catch{}
  }
 };
 const updateWinResult=(r,label)=>{
  if(r&&r.clientW&&r.clientH){
   state.winW=r.clientW;state.winH=r.clientH;save();
   $('winCurSize').textContent=r.clientW+' × '+r.clientH;
   $('customW').value=r.clientW;$('customH').value=r.clientH;
   notify((label||'窗口画面已调整为 ')+r.clientW+' × '+r.clientH);
  }
 };
 const applyWinSize=async(w,h)=>{
  if(!api||!api.resize_window)return;
  const r=await api.resize_window(w,h);
  updateWinResult(r,'窗口画面已调整为 ');
 };
 $('sizeBtn').onclick=async e=>{
  e.stopPropagation();
  const open=$('sizePop').hidden;
  closeHudPops();
  if(open){await refreshSizePop();$('sizePop').hidden=false;$('sizeBtn').classList.add('on');$('reader').classList.add('hud-pop')}
 };
 $('matchGameSize').onclick=()=>applyWinSize(+$('matchGameSize').dataset.w||1280,+$('matchGameSize').dataset.h||720);
 $('winShrink').onclick=async()=>{if(api&&api.scale_window)updateWinResult(await api.scale_window(0.9),'窗口已缩小至 ')};
 $('winGrow').onclick=async()=>{if(api&&api.scale_window)updateWinResult(await api.scale_window(1.1),'窗口已放大至 ')};
 $('winFit169').onclick=async()=>{if(api&&api.fit_aspect_16_9)updateWinResult(await api.fit_aspect_16_9(),'已对齐 16:9：')};
 for(const b of $('sizePop').querySelectorAll('[data-size]')){
  b.onclick=()=>{const [w,h]=b.dataset.size.split('x').map(Number);applyWinSize(w,h)};
 }
 $('applyCustomSize').onclick=()=>{
  const w=Math.max(800,Math.min(3840,+$('customW').value||1280));
  const h=Math.max(450,Math.min(2160,+$('customH').value||720));
  applyWinSize(w,h);
 };
 $('qL2dZoom').oninput=()=>{
  setSceneZoom(+$('qL2dZoom').value/100);
 };
 setStandOffset(state.standOffset);
 $('standOffset').oninput=e=>setStandOffset(e.target.value);
 $('standOffset').onchange=()=>save();
 $('resetStand').onclick=()=>{setStandOffset(0);save()};
 $('resetZoom').onclick=()=>{
  resetSceneView();
  notify('已重置画面位置与缩放');
 };
 $('panBtn').onclick=e=>{
  e.stopPropagation();
  closeHudPops();
  setPanMode(!panMode);
  if(panMode)notify('拖动模式已开启：左键拖动画面 · 滚轮缩放 · 右键退出');
 };
 $('volPop').onclick=$('sizePop').onclick=e=>e.stopPropagation();

 // Dedicated Drag Tool Mode on #scene (active ONLY when panMode is ON — zero conflict with normal dialogue clicks!)
 let sceneDrag=null;
 const sceneEl=$('scene');
 sceneEl.addEventListener('pointerdown',e=>{
  if(!panMode||e.button!==0||!current)return;
  if(!$('volPop').hidden||!$('sizePop').hidden||!$('history').hidden)return;
  sceneDrag={id:e.pointerId,lx:e.clientX,ly:e.clientY};
  $('reader').classList.add('panning');
  try{sceneEl.setPointerCapture(e.pointerId)}catch{}
 });
 sceneEl.addEventListener('pointermove',e=>{
  if(!panMode||!sceneDrag||e.pointerId!==sceneDrag.id)return;
  const dx=e.clientX-sceneDrag.lx,dy=e.clientY-sceneDrag.ly;
  sceneDrag.lx=e.clientX;sceneDrag.ly=e.clientY;
  if(Live2DStage.activeId()){
   Live2DStage.panByPixels(dx,dy);
  }else{
   view2d.panX=Math.max(-960,Math.min(960,view2d.panX+dx));
   view2d.panY=Math.max(-640,Math.min(640,view2d.panY+dy));
   apply2dView();
  }
 });
 const endSceneDrag=e=>{
  if(!sceneDrag||e.pointerId!==sceneDrag.id)return;
  try{sceneEl.releasePointerCapture(e.pointerId)}catch{}
  sceneDrag=null;
  $('reader').classList.remove('panning');
 };
 sceneEl.addEventListener('pointerup',endSceneDrag);
 sceneEl.addEventListener('pointercancel',endSceneDrag);
 sceneEl.addEventListener('dblclick',()=>{
  if(!current)return;
  const lp=Live2DStage.getPan();
  const modified=Live2DStage.activeId()?(Math.abs(Live2DStage.getZoom()-1)>0.01||Math.abs(lp.x)>0.005||Math.abs(lp.y)>0.005):(Math.abs(view2d.zoom-1)>0.01||Math.abs(view2d.panX)>1||Math.abs(view2d.panY)>1);
  if(!panMode&&!modified)return;
  resetSceneView();
  notify('已重置画面位置与缩放');
 });

 // Auto-hide top & bottom reader HUD whenever pointer is outside their edge zones
 $('reader').addEventListener('mousemove',e=>{
  if(!current)return;
  const topZone=e.clientY<=78||!!e.target.closest('#top,.hudPop');
  const botZone=e.clientY>=window.innerHeight-62||!!e.target.closest('#bottom');
  $('reader').classList.toggle('hud-top',topZone);
  $('reader').classList.toggle('hud-bottom',botZone);
 });
 $('reader').addEventListener('mouseleave',()=>{
  $('reader').classList.remove('hud-top','hud-bottom');
 });

 $('hide').onclick=()=>{closeHudPops();$('reader').classList.toggle('clean')};
 $('full').onclick=()=>api.fullscreen();
 const handleStageClick=()=>{
  if(!$('volPop').hidden||!$('sizePop').hidden){closeHudPops();return}
  if(!$('history').hidden)historyPanel();
  else if($('reader').classList.contains('clean'))$('hide').click();
  else advanceOrFinish();
 };
 $('scene').onclick=()=>{if(panMode)return;handleStageClick()};
 $('caption').onclick=()=>{if(panMode)return;handleStageClick()};
 $('log').onclick=$('closeLog').onclick=historyPanel;
 document.addEventListener('keydown',e=>{
  if(PackManager.isOpen()&&e.key==='Escape'){PackManager.close();e.preventDefault();return}
  if(SpriteStudio.handleKey(e))return;
  if(!$('dlQueuePop').hidden&&e.key==='Escape'){DownloadQueue.toggleDrawer(false);e.preventDefault();return}
  if(DownloadCenter.isOpen()&&e.key==='Escape'){
   if(document.activeElement===$('dlCenterSearch')){$('dlCenterSearch').blur();e.preventDefault();return}
   DownloadCenter.close();e.preventDefault();return;
  }
  if(!current||document.querySelector('dialog[open]'))return;
  if(!$('volPop').hidden||!$('sizePop').hidden){if(e.key==='Escape'){closeHudPops();e.preventDefault()}return}
  if(!$('history').hidden){if(e.key==='Escape')historyPanel();return}
  if(panMode&&e.key==='Escape'){setPanMode(false);e.preventDefault();return}
  const k=e.key.length===1?e.key.toLowerCase():e.key;
  const action=({
   'Escape':()=>{if($('reader').classList.contains('clean'))$('hide').click();else leave()},
   'ArrowLeft':()=>move(-1),'ArrowRight':()=>advanceOrFinish(),' ':()=>advanceOrFinish(),
   'a':()=>$('auto').click(),'h':()=>$('hide').click(),'f':()=>$('full').click(),
   'r':()=>$('replayVoice').click(),'m':()=>$('muteBtn').click()
  })[k];
  if(action){e.preventDefault();action()}
 });
}

function updateHeaderStats(){
 $('dlGameFolder').title=db.gameFolder?'当前游戏目录：'+db.gameFolder+'（点击更换）':'请选择包含 ドットアビスX.exe 的游戏根目录';
 const people=db.groups.filter(g=>g.section==='cast'&&(state.showUncached||db.entries.some(e=>e.group===g.id&&e.cached))).length;
 const mc=db.modConfig||{};
 $('stats').textContent=people+' 名角色　·　'+(db.cachedTotal||0)+' 段已缓存　·　'+db.translated+' 段汉化　·　'+db.liveReady+' 段 Live2D　·　'+db.voiced+' 段语音';
 const tags=[];
 if(mc.installed){
  if(!state.dynamicMosaic)tags.push('去码');
  if(!state.voiceInterruption)tags.push('语音连贯');
  if(mc.translationEnabled)tags.push('汉化');
 }
 const packSuffix=db.installedPacks?' + '+db.installedPacks+' 资源包':'';
 if(db.standaloneMode){
  $('status').textContent='●　独立模式'+(db.installedPacks?' ('+db.installedPacks+' 个资源包)':' (未载入资源包)');
 }else{
  $('status').textContent='●　离线就绪'+(db.mods.length?'　/　'+db.mods.join(' · ')+(tags.length?' ('+tags.join('·')+')':''):'')+packSuffix;
 }
 $('syncTrans').hidden=!db.missingTranslations;
 if(db.missingTranslations)$('syncTrans').textContent='⬇ 补全汉化 ('+db.missingTranslations+')';
 $('details').textContent='已检查 '+db.files.toLocaleString()+' 个缓存文件（含 '+db.liveReady+' 段完整 Live2D、'+db.voiced+' 段语音、'+db.translated+' 段本地汉化'+(db.missingTranslations?'，另有 '+db.missingTranslations+' 段可自动从 AbyssMod 源补全':'')+'）。启动时自动同步，读取 BepInEx/config/AbyssMod.cfg 的去码、语音不打断、缩放与汉化配置。'+(db.issues.length?' 有 '+db.issues.length+' 段无法读取。':'');
}

async function sync(force){
 if(scanning)return;
 scanning=true;$('refresh').disabled=true;$('retry').hidden=true;
 $('loader').hidden=false;
 const check=setInterval(async()=>{$('progress').textContent=await api.progress()||'正在整理剧情和译文…'},500);
 try{
  db=await api.library(force);images.clear();pending=[];SpriteStudio.invalidate();DownloadCenter.invalidate();
  const mc=db.modConfig||{};
  if(state.dynamicMosaic===undefined)state.dynamicMosaic=!!mc.dynamicMosaic;
  if(state.voiceInterruption===undefined)state.voiceInterruption=!!mc.voiceInterruption;
  if(mc.novelLive2DScale)Live2DStage.setZoom(mc.novelLive2DScale);
  updateHeaderStats();
  render();$('loader').hidden=true;
  $('groups').querySelector('.on')?.scrollIntoView({block:'nearest'});
  if(force)notify('同步完成：本机可读 '+db.entries.length+' 段');
 }catch(err){
  console.error(err);$('progress').textContent='读取失败，请确认游戏目录和缓存可用，或导入 .dabpack 资源包。';$('retry').hidden=false;$('loaderImportPack').hidden=false;
 }finally{clearInterval(check);scanning=false;$('refresh').disabled=false}
}

window.addEventListener('pywebviewready',async()=>{
 api=window.pywebview.api;
 try{
  state={lang:'cn',size:23,textSpeed:'normal',speed:4,chain:false,atmosphere:true,muted:false,showUncached:false,volVoice:100,volBgv:55,volBgm:35,volSe:65,stars:[],read:{},...await api.preferences()};
  group=state.group||'';$('cnOnly').checked=!!state.cnOnly;$('showUncached').checked=!!state.showUncached;
  document.body.style.setProperty('--size',state.size+'px');syncTextSpeedBtn();bind();await sync(false);
  DownloadQueue.pollOnce();
  setInterval(async()=>{
   if(db&&!loading&&!scanning&&!current&&!DownloadQueue.isActive()&&!document.querySelector('dialog[open]')&&await api.changed()){
    await DownloadQueue.quietRefresh();
   }
  },7000);
 }catch(err){console.error(err);$('progress').textContent='初始化失败，请重新打开剧场。'}
});
