(() => {
  // Tone mode uses the actual generator in the UI. Keep the Blob
  // so our fixture need not fetch a blob: URL forbidden by the production CSP.
  const realURL = URL.createObjectURL.bind(URL);
  const probe = window.__probe = { worklets: 0, blocks: 0, fallback: 0, calls: 0, settings: [] };
  let blob, ctx, playback, stream;
  URL.createObjectURL = x => {
    if (x.type === 'audio/wav') { blob=x; probe.wavBytes=x.size; }
    return realURL(x);
  };
  window.AudioContext = new Proxy(AudioContext, {construct(C, args) {
    ctx=window.scenario.sampleRate ? new C({sampleRate:window.scenario.sampleRate}) : new C(...args);
    probe.sampleRate=ctx.sampleRate;
    return ctx;
  }});
  window.AudioWorkletNode = new Proxy(AudioWorkletNode, {construct(C, args) {
    const n=new C(...args);
    probe.worklets++;
    n.port.addEventListener("message", e => {
      if(e.data.samples?.length > 0) probe.blocks++;
    });
    n.port.start();
    return n;
  }});
  const oldScript = AudioContext.prototype.createScriptProcessor;
  AudioContext.prototype.createScriptProcessor = function(...args) {
    probe.fallback++;
    return oldScript.apply(this, args);
  };
  const music=!!window.scenario.music;
  const baseline=music ? .6 : .24;
  function gate({muted, probe_ms=0}) {
    probe.settings.push([muted, probe_ms]);
    if (!playback || ctx.state==="closed") return;
    const t=ctx.currentTime;
    playback.offset.delayTime.setValueAtTime(baseline + (window.scenario.late + probe_ms)/1000, t);
    playback.gate.gain.setValueAtTime(muted ? 0 : .29, t);
  }
  const realFetch=window.fetch;
  window.fetch = async (...args) => {
    const result = await realFetch(...args);
    if(result.ok && /api\/mute$/.test(String(args[0]))) gate(JSON.parse(args[1].body));
    return result;
  };
  // No forwarding under any circumstances. Microphone and camera are also
  // disabled by the test server's Permissions-Policy and the browser has fake devices.
  Object.defineProperty(navigator.mediaDevices, 'getUserMedia', {value:async () => {
    probe.calls++;
    const out=ctx.createMediaStreamDestination();
    const src=ctx.createBufferSource();
    src.buffer=music ? window.synthTrack(ctx,probe) : await ctx.decodeAudioData(await blob.arrayBuffer());
    src.loop=music;
    const ref=ctx.createDelay(1);
    ref.delayTime.value=baseline;
    const refGain=ctx.createGain();
    refGain.gain.value=.33;
    function speaker(delay, gain, low, high) {
      let chain=src.connect(delay);
      if (music) {
        for(const [type, cutoff] of [["highpass",low],["lowpass",high]]) {
          const filter=ctx.createBiquadFilter();
          filter.type=type;
          filter.frequency.value=cutoff;
          chain=chain.connect(filter);
        }
      }
      chain.connect(gain).connect(out);
    }
    speaker(ref,refGain,65,8800);
    function reflection(node, lag, volume) {
      const dt=ctx.createDelay(1), mix=ctx.createGain();
      dt.delayTime.value=lag;
      mix.gain.value=volume;
      node.connect(dt).connect(mix).connect(out);
    }
    reflection(refGain, .011, .21);
    // Accommodate the 850 ms diagnostic run plus 480 ms probe and 240 ms baseline.
    const offset=ctx.createDelay(2.5), target=ctx.createGain();
    speaker(offset,target,140,5400);
    reflection(target, .018, -.18);
    if (music) {
      reflection(refGain, .006, -.17);
      reflection(refGain, .037, .10);
      reflection(target, .008, .22);
      reflection(target, .047, .10);
    }
    playback={src,offset,gate:target,out};
    stream=out.stream;
    gate({muted:false});
    src.start(0, window.scenario.offset);
    return stream;
  }});
  window.__health=()=>({...probe, closed:ctx?.state==='closed', tracks:stream?.getTracks().map(t=>t.readyState)});
})();
