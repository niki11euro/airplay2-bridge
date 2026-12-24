// Deterministic 127 BPM original music for the synthetic microphone only.
// Nothing here connects to a sound device or uses the meter's test signal.
window.synthTrack = (ctx, probe) => {
  const hz=24000, beat=60/127, bars=36, tau=2*Math.PI;
  const buffer=ctx.createBuffer(1, Math.ceil(hz*bars*4*beat), hz);
  const a=buffer.getChannelData(0);
  let seed=0xfa5b3791;
  function noise() {
    seed ^= seed<<13; seed ^= seed>>>17; seed ^= seed<<5;
    return seed/2147483648;
  }
  function hit(time, length, fn) {
    const start=Math.round(time*hz);
    for(let i=0; i<hz*length && start+i<a.length; ++i) {
      if(start+i>=0) a[start+i]+=fn(i/hz);
    }
  }
  // The repeated bass and percussion groove are intentional sources of
  // competing autocorrelation peaks. Individual drum hits are not looped.
  const roots=[55,43.654,65.406,49];
  const motif=[12,19,24,27,19,15,22,17,12,24,22,15,24,19,27,19];
  for(let n=0; n<bars*16; n++) {
    const step=n%16, t=n*beat/4, bar=n>>4, root=roots[bar%4];
    if(step%4===0) {
      const gain=.43+.023*noise();
      hit(t,.41,u=>gain*((1-Math.exp(-u*2300))*Math.exp(-u*11)*
          Math.sin(tau*(53*u+3.1*(1-Math.exp(-u*52)))) + .5*Math.exp(-u*240)*noise()));
    }
    if(step===4 || step===12 || (step===15 && bar%4===3)) {
      const gain=step===15?.10:.23;
      let last=0;
      hit(t+.003*noise(),.31,u=>{
        const w=noise(), out=gain*(Math.exp(-u*23)*(w+.45*last)+
          .65*Math.sin(tau*196*u)*Math.exp(-u*33));
        last=w; return out;
      });
      for(const dt of [.008,.015,.022])
        hit(t+dt,.16,u=>gain*.31*Math.exp(-u*42)*noise());
    }
    if(n%2===0 || noise()>.15) {
      const open=step%4===2, level=(open?.135:.065)*(1+.15*noise());
      let last=0;
      hit(t+.003*noise(),open?.26:.06,u=>{
        const w=noise(), out=level*(w-last)*Math.exp(-u*(open?19:85));
        last=w; return out;
      });
    }
    if([0,3,6,8,11,14].includes(step)) {
      const f=step===14 ? root*2 : root;
      hit(t,.265,u=>.21*Math.min(1,u/.008,(.265-u)/.024)*Math.exp(-4*u)*
         (Math.sin(tau*f*u)+.37*Math.sin(tau*2*f*u)+.17*Math.sin(tau*3*f*u)));
    }
    if(step%2===0 && (step!==6 || bar%2)) {
      const f=root*2**(motif[(n/2+bar*3)%motif.length]/12);
      const volume=.096+.019*noise();
      hit(t+.005,.41,u=>{
        const x=tau*f*u+.015*Math.sin(tau*4*u);
        return volume*Math.min(1,u/.006)*Math.exp(-9*u)*
          (Math.sin(x)+.4*Math.sin(2.003*x)+.3*Math.sin(3*x)+.16*Math.sin(5.01*x));
      });
    }
  }
  let peak=0, energy=0;
  for(let i=0;i<a.length;i++) {
    const v=a[i]=.82*Math.tanh(a[i]*1.8);
    peak=Math.max(peak,Math.abs(v)); energy+=v*v;
  }
  probe.music={bpm:127,peak,rms:Math.sqrt(energy/a.length),duration:buffer.duration};
  return buffer;
};
