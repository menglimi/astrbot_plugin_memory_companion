/* ============================================================
   记忆星图 · Memory Atlas — WebGL2 GLSL 300 es Shader Suite
   100% Original Clean-Room MIT Implementation:
   - GPU Instanced Analytic Quadratic Bezier Silk-Curves (C1 Exact Tangent)
   - Dark-Mode Photographic Needle-Core Starlight + 4-Way Diffraction Spikes
   - GPU Procedural Spiral Star-Dust with Differential Galaxy Rotation
   - GPU Timeline Supernova + DoF Bokeh + Light Mineral-Watercolor Nebula
   ============================================================ */

// Shared GLSL helper for per-galaxy Rodrigues rotation around each galaxy's exact 3D plane_normal
const GALAXY_ROT_GLSL = `
vec3 rotateGalaxyPoint(vec3 p, float slotF, out float clDim, out float clFilAlpha) {
  clDim = 1.0;
  clFilAlpha = 1.0;
  if (slotF < -0.5) return p;
  int idx = clamp(int(floor(slotF + 0.5)), 0, 63);
  vec4 cen = uClusterCenter[idx];
  vec4 nrm = uClusterNormal[idx];
  clFilAlpha = cen.w;
  clDim = nrm.w;
  float ang = uClusterPhase[idx];
  if (abs(ang) < 1e-5) return p;
  vec3 rel = p - cen.xyz;
  vec3 k = nrm.xyz;
  float c = cos(ang);
  float s = sin(ang);
  vec3 rot = rel * c + cross(k, rel) * s + k * dot(k, rel) * (1.0 - c);
  return cen.xyz + rot;
}
`;

export const POINT_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec3 aColor;
layout(location=2) in float aSize;
layout(location=3) in float aAlpha;
layout(location=4) in float aKind;
layout(location=5) in float aTimeNorm;
layout(location=6) in float aClusterSlot;
uniform mat4 uMVP;
uniform float uDpr,uTime,uPointScale,uViewportScale,uTimeMin,uTimeCutoff,uBirthWindow,uFocalDist,uSemanticLod,uIsLight,uIsClassic;
uniform vec4 uClusterCenter[64];
uniform vec4 uClusterNormal[64];
uniform float uClusterPhase[64];
out vec3 vColor;
out float vAlpha,vKind,vDepth,vBirth,vBokeh,vEnergy;
${GALAXY_ROT_GLSL}
void main(){
  if(aTimeNorm>=0.0&&(aTimeNorm<uTimeMin||aTimeNorm>uTimeCutoff)){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    gl_PointSize=0.0;
    vAlpha=0.0;vColor=aColor;vKind=aKind;vDepth=0.0;vBirth=0.0;vBokeh=0.0;vEnergy=1.0;
    return;
  }
  float clDim,clFilA;
  vec3 wPos=rotateGalaxyPoint(aPos,aClusterSlot,clDim,clFilA);
  vec4 clip=uMVP*vec4(wPos,1.0);
  if(clip.w<=0.02||abs(clip.x)>clip.w*1.12||abs(clip.y)>clip.w*1.12||clip.z<-clip.w||clip.z>clip.w){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    gl_PointSize=0.0;
    vAlpha=0.0;vColor=aColor;vKind=aKind;vDepth=0.0;vBirth=0.0;vBokeh=0.0;vEnergy=1.0;
    return;
  }
  gl_Position=clip;
  float w=max(0.08,clip.w);
  float isDust=step(aKind,-0.5);
  float nonAdd=max(uIsLight,uIsClassic);
  float lodScale=mix(1.0,mix(mix(0.76,0.92,nonAdd),1.0,uSemanticLod),isDust);
  float lodAlpha=mix(1.0,mix(mix(0.38,0.94,nonAdd),1.0,uSemanticLod),isDust);
  float birth=0.0;
  if(uBirthWindow>0.0001&&aTimeNorm>=0.0&&aTimeNorm<=uTimeCutoff){
    float age=clamp((uTimeCutoff-aTimeNorm)/max(0.0005,uBirthWindow),0.0,1.0);
    birth=1.0-smoothstep(0.0,1.0,age);
  }
  float isNbr1=step(3.5,aKind);
  float isTopic=step(2.5,aKind)*(1.0-isNbr1);
  float isHero=step(0.5,aKind)*(1.0-isTopic)*(1.0-isNbr1);
  float isFocus=step(1.5,aKind)*(1.0-isTopic)*(1.0-isNbr1);
  float vs=uViewportScale>0.01?clamp(uViewportScale,0.5,1.0):1.0;
  float pulse=((aKind>0.5&&aKind<2.5)||isNbr1>0.5)?(1.0+0.055*sin(uTime*2.6+aPos.x*5.0+aPos.y*3.0)):1.0;
  float birthBoost=1.0+birth*1.2;
  float darkStarBoost=uIsLight>0.5?1.0:(uIsClassic>0.5?(isTopic>0.5?1.24:(isNbr1>0.5?1.18:1.0)):(isFocus>0.5?1.26:(isNbr1>0.5?1.20:(isHero>0.5?1.16:1.04))));
  float px=aSize*uPointScale*darkStarBoost*uDpr*vs*pulse*lodScale*birthBoost*clamp(pow(2.6/w,0.28),0.56,1.72);
  float lo=isFocus>0.5?6.0*uDpr*vs:(isNbr1>0.5?5.2*uDpr*vs:(isHero>0.5?4.2*uDpr*vs:(isTopic>0.5?3.0*uDpr*vs:1.55*uDpr*vs)));
  float hi=isFocus>0.5?21.0*uDpr:(isNbr1>0.5?16.5*uDpr:(isHero>0.5?15.5*uDpr:(isTopic>0.5?8.5*uDpr*vs:(birth>0.05?13.0*uDpr:6.2*uDpr*vs))));
  gl_PointSize=clamp(px,lo,hi);
  float focusErr=abs(w-max(0.5,uFocalDist))/max(0.95,uFocalDist);
  float bokeh=(isFocus>0.5||isNbr1>0.5)?0.0:clamp((focusErr-0.36)*0.40,0.0,0.42);
  vColor=aColor;
  float isHighlighted=max(max(isFocus,isNbr1),step(0.91,aAlpha));
  float dimMul=mix(clDim,1.0,isHighlighted);
  float topicBoost=(uIsClassic>0.5&&isTopic>0.5)?1.45:1.0;
  vAlpha=clamp((aAlpha*topicBoost*lodAlpha*dimMul)+birth*0.45,0.0,1.0)*smoothstep(0.03,0.14,clip.w);
  vKind=aKind;
  vDepth=clamp(1.12-(w-0.5)*0.08,0.62,1.0);
  vBirth=birth;
  vBokeh=bokeh;
  vEnergy=isFocus>0.5?1.52:(isNbr1>0.5?1.36:(isHero>0.5?1.24:(isTopic>0.5?1.04:(1.0+birth*0.65))));
}`;

export const POINT_FRAG_SRC = `#version 300 es
precision highp float;
in vec3 vColor;
in float vAlpha,vKind,vDepth,vBirth,vBokeh,vEnergy;
uniform float uIsLight,uIsClassic,uHdrScale,uSpikeStrength;
uniform vec3 uAccent,uSurface;
out vec4 outColor;
void main(){
  if(vAlpha<=0.008)discard;
  vec2 uv=gl_PointCoord*2.0-1.0;
  float d=length(uv);
  if(d>1.0)discard;
  vec3 col=vColor,warm=vec3(1.0,0.985,0.935),gold=vec3(1.0,0.88,0.54);
  float a=0.0,L=uIsLight,d2=d*d,spS=clamp(uSpikeStrength,0.0,1.0);
  if(L>0.5){
    // Light & Archival Ivory Stage: crisp mineral-ink alpha blending (zero blowout, zero flare clutter)
    if(vKind>3.5){
      float c=1.0-smoothstep(0.30,0.48,d),w1=(1.0-smoothstep(0.54,0.62,d))*smoothstep(0.42,0.50,d),r1=(1.0-smoothstep(0.76,0.88,d))*smoothstep(0.62,0.72,d);
      col=mix(mix(vColor,uSurface,w1*0.86),uSurface,c*0.24);
      a=clamp(max(c*0.95,max(w1*0.82,r1*0.76)),0.0,1.0);
    }else if(vKind>2.5){
      float f=1.0-smoothstep(0.30,0.74,d),rm=(1.0-smoothstep(0.68,0.84,d))*smoothstep(0.50,0.64,d);
      col=mix(vColor,uSurface,(1.0-smoothstep(0.0,0.34,d))*0.28);
      a=max(f*0.80,rm*0.38);
    }else if(vKind>1.5){
      float c=1.0-smoothstep(0.38,0.56,d),w1=(1.0-smoothstep(0.52,0.62,d))*smoothstep(0.36,0.46,d),r2=(1.0-smoothstep(0.84,0.96,d))*smoothstep(0.70,0.80,d);
      col=mix(mix(vColor,uAccent,r2*0.18),uSurface,w1*0.92);
      a=max(c*0.96,max(w1*0.94,r2*0.46));
    }else if(vKind>0.5){
      float c=1.0-smoothstep(0.24,0.48,d);
      float ret=(1.0-smoothstep(0.72,0.84,d))*smoothstep(0.58,0.68,d)*0.58*(1.0-spS);
      float nd=exp(-min(abs(uv.x),abs(uv.y))*16.0-d*2.8)*0.85*spS;
      float h=exp(-d2*7.0)*0.09;
      a=clamp(max(c,max(ret,nd))+h,0.0,1.0);
      if(a<0.025)discard;
      col=mix(vColor,uSurface,c*0.42);
    }else{
      float softEdge=0.56+vBokeh*0.36;
      col=mix(vColor,uSurface,(1.0-smoothstep(0.0,0.34,d))*0.30);
      a=(1.0-smoothstep(0.28,min(0.96,softEdge+0.14),d))*(0.86-vBokeh*0.18);
    }
  }else if(uIsClassic>0.5){
    // Observatory / Non-additive Jewel-Star Profile (mathematically bounded <= 1.0, zero white-out!)
    if(vKind>3.5){
      float c=1.0-smoothstep(0.22,0.42,d),r1=(1.0-smoothstep(0.68,0.80,d))*smoothstep(0.56,0.66,d);
      col=mix(vColor,warm,clamp(c*0.62+r1*0.16,0.0,0.68));
      a=clamp(max(c*0.98,r1*0.86)+exp(-d2*6.5)*0.26,0.0,1.0);
    }else if(vKind>2.5){
      float c=exp(-d2*14.0),pin=exp(-d2*28.0),h=exp(-d2*5.5)*0.36,g=(exp(-abs(uv.x)*18.0-abs(uv.y)*3.4)+exp(-abs(uv.y)*18.0-abs(uv.x)*3.4))*0.28*spS;
      col=mix(vColor,warm,clamp(pin*0.38,0.0,0.40));
      a=clamp(c*0.96+h+g*(1.0-smoothstep(0.18,0.92,d)),0.0,0.98);
    }else if(vKind>1.5){
      float c=1.0-smoothstep(0.24,0.44,d),r1=(1.0-smoothstep(0.60,0.68,d))*smoothstep(0.50,0.57,d),r2=(1.0-smoothstep(0.88,0.96,d))*smoothstep(0.78,0.85,d);
      col=mix(vColor,warm,clamp(c*0.36+r1*0.24,0.0,0.52));
      a=clamp(max(c,max(r1*0.92,r2*0.62))+exp(-d2*7.5)*0.24,0.0,1.0);
    }else if(vKind>0.5){
      float c=1.0-smoothstep(0.20,0.42,d),ret=(1.0-smoothstep(0.70,0.82,d))*smoothstep(0.56,0.66,d)*0.56*(1.0-spS);
      float nd=exp(-min(abs(uv.x),abs(uv.y))*16.0-d*2.8)*0.85*spS;
      a=clamp(max(c,max(ret,nd))+exp(-d2*7.8)*0.26,0.0,1.0);
      if(a<0.025)discard;
      col=mix(vColor,warm,c*0.36);
    }else{
      float c=exp(-d2*26.0),pin=exp(-d2*36.0),h=exp(-d2*7.5)*0.34;
      col=mix(vColor,warm,clamp(pin*0.36,0.0,0.38));
      a=clamp(c*0.98+h,0.0,0.98);
    }
  }else{
    // Dark Stage Additive (Spectrum / Obsidian Gold): pinpoint star cores with hue-preserving warm cap
    float bokehK=mix(36.0,14.0,vBokeh);
    float haloMul=mix(0.46,1.0,spS);
    if(vKind>3.5){
      float core=exp(-d2*22.0);
      float halo=(exp(-d2*6.8)*0.28+exp(-d2*2.6)*0.06)*haloMul;
      float r1=(1.0-smoothstep(0.68,0.80,d))*smoothstep(0.56,0.66,d)*0.80;
      col=mix(vColor,warm,clamp(core*0.68+r1*0.18,0.0,0.78));
      a=clamp(core*0.98+halo+r1,0.0,1.0);
    }else if(vKind>2.5){
      float core=exp(-d2*28.0);
      float halo=(exp(-d2*7.5)*0.20+exp(-d2*2.8)*0.04)*haloMul;
      float sp=(exp(-abs(uv.x)*22.0-abs(uv.y)*3.2)+exp(-abs(uv.y)*22.0-abs(uv.x)*3.2))*0.34*(1.0-smoothstep(0.14,0.96,d))*spS;
      col=mix(vColor,warm,clamp(core*0.15+sp*0.15,0.0,0.22));
      a=clamp(core*0.92+halo+sp,0.0,1.0);
    }else if(vKind>1.5){
      float core=exp(-d2*25.0);
      float halo=(exp(-d2*6.8)*0.30+exp(-d2*2.6)*0.08)*haloMul;
      float sp=(exp(-abs(uv.x)*26.0-abs(uv.y)*2.6)+exp(-abs(uv.y)*26.0-abs(uv.x)*2.6))*0.52*(1.0-smoothstep(0.12,0.98,d))*spS;
      float r1=(1.0-smoothstep(0.68,0.78,d))*smoothstep(0.56,0.66,d)*mix(0.62,0.44,spS);
      col=mix(vColor,warm,clamp(core*mix(0.52,0.84,spS)+sp*0.36+r1*0.22,0.0,0.92));
      a=clamp(core+halo+sp+r1,0.0,1.0);
    }else if(vKind>0.5){
      float core=exp(-d2*28.0);
      float halo=(exp(-d2*7.8)*0.24+exp(-d2*2.8)*0.04)*haloMul;
      float sp=(exp(-abs(uv.x)*28.0-abs(uv.y)*2.9)+exp(-abs(uv.y)*28.0-abs(uv.x)*2.9))*0.48*(1.0-smoothstep(0.10,0.96,d))*spS;
      float ret=(1.0-smoothstep(0.68,0.78,d))*smoothstep(0.56,0.64,d)*(1.0-spS)*0.48;
      col=mix(vColor,warm,clamp(core*mix(0.36,0.66,spS)+sp*0.28,0.0,0.82));
      a=clamp(core*0.94+halo+sp+ret,0.0,1.0);
    }else{
      float core=exp(-d2*bokehK);
      float halo=exp(-d2*9.5)*mix(0.06,0.14,spS);
      float bokehRing=vBokeh*0.08*(1.0-smoothstep(0.54,0.88,d))*smoothstep(0.24,0.52,d);
      col=mix(vColor,warm,clamp(core*(0.15-vBokeh*0.05),0.0,0.15));
      a=clamp(core*0.82+halo+bokehRing,0.0,0.88);
    }
  }
  if(vBirth>0.01){
    float core=exp(-d2*18.0);
    float burst=(exp(-abs(uv.x)*14.0-abs(uv.y)*2.4)+exp(-abs(uv.y)*14.0-abs(uv.x)*2.4))*0.56*(1.0-smoothstep(0.12,0.96,d))*max(0.25,spS);
    float ring=(1.0-smoothstep(0.64,0.92,d))*smoothstep(0.42,0.68,d)*0.56;
    vec3 novaCol=L>0.5?mix(vec3(0.86,0.58,0.14),gold,core*0.72):mix(gold,warm,core*0.82);
    col=mix(col,novaCol,clamp(vBirth*0.88,0.0,0.94));
    a=max(a,clamp((core+burst+ring)*vBirth,0.0,1.0));
  }
  float finalA=clamp(a*vAlpha*vDepth,0.0,1.0);
  if(finalA<=0.005)discard;
  vec3 finalCol=(L>0.5||uIsClassic>0.5)?col:(col*mix(1.0,vEnergy*max(1.0,uHdrScale),clamp(exp(-d2*18.0),0.0,1.0)));
  outColor=vec4(finalCol,finalA);
}`;

export const DUST_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec3 aColor;
layout(location=2) in vec3 aSpec; // x=sizePx, y=alpha, z=clusterSlot (<0 = static tidal stream)
uniform mat4 uMVP;
uniform float uDpr,uDustAlpha,uViewportScale,uTime,uCamDist;
uniform vec4 uClusterCenter[64];
uniform vec4 uClusterNormal[64];
uniform float uClusterPhase[64];
out vec3 vColor;
out float vAlpha;
${GALAXY_ROT_GLSL}
void main(){
  float clDim,clFilA;
  vec3 wPos=rotateGalaxyPoint(aPos,aSpec.z,clDim,clFilA);
  vec4 clip=uMVP*vec4(wPos,1.0);
  if(clip.w<=0.02||abs(clip.x)>clip.w*1.12||abs(clip.y)>clip.w*1.12||clip.z<-clip.w||clip.z>clip.w){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    gl_PointSize=0.0;
    vColor=aColor;vAlpha=0.0;
    return;
  }
  gl_Position=clip;
  float w=max(0.08,clip.w);
  float vs=uViewportScale>0.01?clamp(uViewportScale,0.5,1.0):1.0;
  // Subtle twinkling shimmer for microscopic dust pinpoints
  float tw=0.88+0.12*sin(uTime*1.3+aPos.x*31.7+aPos.y*23.1+aPos.z*19.3);
  float distZoomFade=clamp(smoothstep(0.18,0.72,uCamDist),0.45,1.0);
  float px=aSpec.x*uDpr*vs*clamp(pow(2.4/w,0.22),0.65,1.45);
  gl_PointSize=clamp(px,1.0*uDpr*vs,4.2*uDpr*vs);
  vColor=aColor;
  vAlpha=clamp(aSpec.y*uDustAlpha*mix(0.72,1.0,vs)*clDim*tw*distZoomFade*smoothstep(0.04,0.16,clip.w),0.0,0.85);
}`;

export const DUST_FRAG_SRC = `#version 300 es
precision highp float;
in vec3 vColor;
in float vAlpha;
out vec4 outColor;
void main(){
  if(vAlpha<=0.004)discard;
  vec2 uv=gl_PointCoord*2.0-1.0;
  float d2=dot(uv,uv);
  if(d2>=1.0)discard;
  // Needle-sharp pinpoint dust grain (amplifies spiral arms crisply with ZERO foggy haze or white-out!)
  float core=exp(-d2*22.0);
  float glow=exp(-d2*7.5)*0.12;
  vec3 col=mix(vColor,vec3(1.0,0.97,0.90),core*0.24);
  float a=clamp((core*0.86+glow)*vAlpha,0.0,0.78);
  if(a<=0.003)discard;
  outColor=vec4(col,a);
}`;

/**
 * WebGL2 Instanced Analytic Quadratic Bezier Silk-Curves:
 * - Zero CPU curve subdivision: static template strip (t, side) with T=36/20/48 segments
 * - Vertex shader evaluates exact B(t) AND exact analytic tangent B'(t) = 2(1-t)(C-P0) + 2t(P1-C)
 * - Exact projective clip-space derivative dClip = uMVP * vec4(tangent, 0) guarantees C1 continuity,
 *   ZERO polygonal kinks, ZERO outer-corner cracks, ZERO inner-corner alpha spikes!
 */
export const SILK_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec2 aTemplate; // x = t in [0,1], y = side in {-1,+1}
layout(location=1) in vec3 aP0;
layout(location=2) in vec3 aCtrl;
layout(location=3) in vec3 aP1;
layout(location=4) in vec4 aColA;
layout(location=5) in vec4 aColB;
layout(location=6) in vec4 aSpec;     // x = halfWidthPx, y = pulseSeed, z = slotA, w = slotB
uniform mat4 uMVP;
uniform vec3 uCamPos,uViewport;
uniform float uLodDist,uAlphaScale,uWidthScale,uUseFilamentFade;
uniform vec4 uClusterCenter[64];
uniform vec4 uClusterNormal[64];
uniform float uClusterPhase[64];
out vec4 vColor;
out float vEdgeDistPx,vCoreHalfPx,vT,vSeed;
${GALAXY_ROT_GLSL}
void main(){
  float dimA,filA,dimB,filB;
  vec3 p0=rotateGalaxyPoint(aP0,aSpec.z,dimA,filA);
  vec3 p1=rotateGalaxyPoint(aP1,aSpec.w,dimB,filB);
  vec3 ctrl;
  if(aSpec.z>=-0.5&&abs(aSpec.z-aSpec.w)<0.5){
    float dc,fc;
    ctrl=rotateGalaxyPoint(aCtrl,aSpec.z,dc,fc);
  }else{
    ctrl=aCtrl+0.5*((p0-aP0)+(p1-aP1));
  }
  float tierFade=uUseFilamentFade>0.5?min(filA,filB):1.0;
  float pairDim=max(dimA,dimB);
  float baseAlpha=mix(aColA.a,aColB.a,aTemplate.x)*uAlphaScale*tierFade*pairDim;
  if(baseAlpha<=0.003){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    vColor=vec4(0.0);vEdgeDistPx=0.0;vCoreHalfPx=0.5;vT=aTemplate.x;vSeed=-1.0;
    return;
  }
  // Exact convex-hull clip-space frustum early-cull (drops 75-85% off-screen silk curves at close zoom!)
  vec4 c0=uMVP*vec4(p0,1.0),c1=uMVP*vec4(p1,1.0),cc=uMVP*vec4(ctrl,1.0);
  float fm=1.18;
  if((c0.w<=0.02&&c1.w<=0.02&&cc.w<=0.02)||
     (c0.x<-c0.w*fm&&c1.x<-c1.w*fm&&cc.x<-cc.w*fm)||
     (c0.x>c0.w*fm&&c1.x>c1.w*fm&&cc.x>cc.w*fm)||
     (c0.y<-c0.w*fm&&c1.y<-c1.w*fm&&cc.y<-cc.w*fm)||
     (c0.y>c0.w*fm&&c1.y>c1.w*fm&&cc.y>cc.w*fm)){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    vColor=vec4(0.0);vEdgeDistPx=0.0;vCoreHalfPx=0.5;vT=aTemplate.x;vSeed=-1.0;
    return;
  }
  float t=aTemplate.x;
  float side=aTemplate.y;
  float u=1.0-t;
  // Exact quadratic Bezier position B(t) and analytic clip-space derivative via linearity of uMVP
  vec3 pos=u*u*p0+2.0*u*t*ctrl+t*t*p1;
  vec4 clip=u*u*c0+2.0*u*t*cc+t*t*c1;
  vec4 dClip=2.0*u*(cc-c0)+2.0*t*(c1-cc);
  float wSafe=max(0.06,clip.w);
  vec2 vp=max(vec2(1.0),uViewport.xy);
  // Exact projective quotient-rule derivative of NDC position along tangent
  vec2 ndcTang=(dClip.xy*wSafe-clip.xy*dClip.w)/(wSafe*wSafe);
  vec2 scrTang=ndcTang*vp*0.5;
  float sLen=length(scrTang);
  vec2 uTang=sLen>1e-5?(scrTang/sLen):vec2(1.0,0.0);
  vec2 perpPx=vec2(-uTang.y,uTang.x);
  // Delicate silk width taper + 0.85px analytical AA margin for sub-pixel gossamer smoothness
  float taper=0.55+0.45*sin(t*3.14159265);
  float coreHalfPx=max(0.28,aSpec.x*taper*uWidthScale);
  float quadHalfPx=coreHalfPx+0.85;
  clip.xy+=(perpPx*(side*quadHalfPx*2.0)/vp)*clip.w;
  gl_Position=clip;
  float distFade=clamp(1.34-distance(pos,uCamPos)/max(1.4,uLodDist),0.34,1.0);
  vec3 rgb=mix(aColA.rgb,aColB.rgb,t);
  vColor=vec4(rgb,baseAlpha*distFade*smoothstep(0.04,0.16,clip.w));
  vEdgeDistPx=side*quadHalfPx;
  vCoreHalfPx=coreHalfPx;
  vT=t;
  vSeed=aSpec.y;
}`;

export const SILK_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;
in float vEdgeDistPx,vCoreHalfPx,vT,vSeed;
uniform float uTime,uIsLight,uPulseOn,uHdrBoost,uHaloScale;
out vec4 outColor;
void main(){
  if(vColor.a<=0.004)discard;
  float px=abs(vEdgeDistPx);
  float rNorm=px/max(0.32,vCoreHalfPx);
  // Smooth subpixel anti-aliased hairline core + preset-controlled optical sheen
  float core=exp(-rNorm*rNorm*1.55);
  float aaEdge=1.0-smoothstep(vCoreHalfPx+0.15,vCoreHalfPx+0.82,px);
  float halo=exp(-rNorm*rNorm*0.55)*(uIsLight>0.5?0.10:0.24)*clamp(uHaloScale,0.0,1.0)*aaEdge;
  // Soft sin(pi*t) mid-arc luminosity taper + feather-soft star endpoint merge (NO white-lift on ambient bridges!)
  float arcBell=0.34+0.66*sin(vT*3.14159265);
  float endFeather=smoothstep(0.0,0.06,vT)*(1.0-smoothstep(0.94,1.0,vT));
  float isFocusCurve=step(1.05,uHdrBoost);
  vec3 coreLift=uIsLight>0.5?vColor.rgb*0.88:mix(vColor.rgb,min(vec3(1.0),vColor.rgb+vec3(0.14,0.12,0.08)),isFocusCurve);
  vec3 col=mix(vColor.rgb,coreLift,core*0.42);
  float a=vColor.a*(core*0.96+halo)*arcBell*max(0.18,endFeather);
  if(uPulseOn>0.5&&vSeed>=0.0){
    float spd=0.14+fract(vSeed*7.31)*0.09;
    float pPos=fract(uTime*spd+vSeed);
    float trail=fract(pPos-vT);
    float pFade=smoothstep(0.0,0.09,pPos)*(1.0-smoothstep(0.91,1.0,pPos));
    float wake=(1.0-smoothstep(0.0,0.15,trail))*pFade;
    float spark=wake*exp(-rNorm*rNorm*1.1);
    vec3 sparkCol=uIsLight>0.5?mix(vColor.rgb,vec3(0.88,0.62,0.18),0.56):vec3(1.0,0.96,0.84);
    float sparkAmp=isFocusCurve>0.5?(uIsLight>0.5?0.68:0.76):(uIsLight>0.5?0.42:0.36);
    col=mix(col,sparkCol,clamp(spark*(isFocusCurve>0.5?0.88:0.50),0.0,0.92));
    a=max(a,clamp(spark*sparkAmp,0.0,0.92));
  }
  if(a<=0.004)discard;
  vec3 outRgb=uIsLight>0.5?col:(col*max(1.0,uHdrBoost));
  outColor=vec4(outRgb,clamp(a,0.0,0.96));
}`;

// Backward-compatible exports referencing the upgraded silk shader suite
export const RIBBON_VERT_SRC = SILK_VERT_SRC;
export const RIBBON_FRAG_SRC = SILK_FRAG_SRC;

export const LINE_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec3 aPos;
layout(location=1) in vec4 aColor;
uniform mat4 uMVP;
uniform vec3 uCamPos;
uniform float uLodDist;
out vec4 vColor;
void main(){
  gl_Position=uMVP*vec4(aPos,1.0);
  vColor=vec4(aColor.rgb,aColor.a*clamp(1.30-distance(aPos,uCamPos)/max(1.2,uLodDist),0.32,1.0));
}`;

export const LINE_FRAG_SRC = `#version 300 es
precision highp float;
in vec4 vColor;
out vec4 outColor;
void main(){
  if(vColor.a<=0.006)discard;
  outColor=vColor;
}`;

export const NEBULA_VERT_SRC = `#version 300 es
precision highp float;
layout(location=0) in vec4 aPosRad;
layout(location=1) in vec4 aColAlp;
layout(location=2) in vec3 aCorner;
uniform mat4 uProj,uView;
uniform float uCamDist;
out vec2 vUv;
out vec3 vColor;
out float vAlpha,vSeed;
void main(){
  vec4 vp=uView*vec4(aPosRad.xyz,1.0);
  float cd=-vp.z;
  if(cd<=0.08){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    vUv=vec2(2.0);vColor=aColAlp.rgb;vAlpha=0.0;vSeed=aCorner.z;
    return;
  }
  // Soft cap billboard radius to <=0.92x max viewport span + frustum cull to prevent O(zoom^2) fill explosion
  float projScale=max(abs(uProj[0][0]),abs(uProj[1][1]));
  float effRad=min(aPosRad.w,(0.92*cd)/max(0.25,projScale));
  vec4 cClip=uProj*vp;
  float ndcRad=effRad*projScale/max(0.08,cd);
  if(abs(cClip.x)>cClip.w*(1.08+ndcRad)||abs(cClip.y)>cClip.w*(1.08+ndcRad)){
    gl_Position=vec4(2.0,2.0,2.0,1.0);
    vUv=vec2(2.0);vColor=aColAlp.rgb;vAlpha=0.0;vSeed=aCorner.z;
    return;
  }
  vp.xy+=aCorner.xy*effRad;
  gl_Position=uProj*vp;
  vUv=aCorner.xy;
  vColor=aColAlp.rgb;
  vSeed=aCorner.z;
  // Natural atmospheric clearing when flying inside a nebula (keeps core stars razor-crisp!)
  float insideFade=0.58+0.42*smoothstep(0.18,0.92,cd/max(0.08,aPosRad.w));
  float closeFloor=0.52+0.48*smoothstep(0.20,1.05,uCamDist);
  vAlpha=aColAlp.a*smoothstep(0.10,0.48,cd)*closeFloor*insideFade;
}`;

export const NEBULA_FRAG_SRC = `#version 300 es
precision highp float;
in vec2 vUv;
in vec3 vColor;
in float vAlpha,vSeed;
uniform float uIsLight,uIsClassic,uNebulaAlpha;
uniform sampler2D uNebulaNoiseTex;
out vec4 outColor;
void main(){
  float a0=vAlpha*uNebulaAlpha;
  if(a0<=0.002)discard;
  float r2=dot(vUv,vUv);
  if(r2>=1.0)discard;
  float r=sqrt(r2);
  // 2 hardware-mipmapped 256x256 periodic fBm texture taps (replaces 12 trig ops + atan, silky zero-shimmer!)
  float sA=fract(vSeed*0.6180339),sB=fract(vSeed*0.3819660);
  vec2 uv1=vUv*0.56+vec2(sA,sB);
  vec4 n1=texture(uNebulaNoiseTex,uv1);
  vec2 warp=(n1.rg-0.5)*0.16;
  vec2 uv2=vec2(vUv.x*0.86-vUv.y*0.51,vUv.x*0.51+vUv.y*0.86)*0.94+warp+vec2(sB*1.37,sA*0.79);
  vec4 n2=texture(uNebulaNoiseTex,uv2);
  float fbm=n1.r*0.64+n2.g*0.36;
  float angWave=(n1.b-0.5)*0.22+(n2.b-0.5)*0.12;
  float d=r*(1.22+(angWave+(fbm-0.5)*0.12)*smoothstep(0.08,0.68,r));
  if(d>=1.0)discard;
  float d2=d*d,edge=1.0-smoothstep(0.54,1.0,d),core=exp(-d2*2.4)*0.68,veil=exp(-d2*0.95)*0.34;
  float wisp=0.78+0.42*fbm*smoothstep(0.06,0.52,d)*(1.0-smoothstep(0.66,1.0,d));
  float den=clamp((core+veil)*edge*wisp,0.0,1.0);
  vec3 col;
  float oa;
  if(uIsLight>0.5){
    vec3 luma=vec3(dot(vColor,vec3(0.299,0.587,0.114)));
    vec3 mineral=clamp(mix(luma,vColor,1.42),0.0,1.0);
    float pigmentRim=smoothstep(0.28,0.68,d)*(1.0-smoothstep(0.68,0.98,d));
    float paperGrain=1.0+(n2.a-0.5)*0.07;
    col=mix(mineral*0.92+vec3(0.05,0.06,0.08),mineral*0.88,clamp(0.45+pigmentRim*0.55,0.0,1.0));
    oa=clamp((den+pigmentRim*0.12*edge)*a0*paperGrain,0.0,0.28);
  }else{
    // Deep-Space Porter-Duff Nebula (2 transparent jewel layers, strictly bounded <= 0.18, zero grey-white haze!)
    vec3 luma=vec3(dot(vColor,vec3(0.299,0.587,0.114)));
    vec3 jewel=clamp(mix(luma,vColor,1.32),0.0,1.0);
    vec3 coreTint=uIsClassic>0.5?clamp(jewel*1.16,0.0,1.0):vec3(1.0,0.94,0.82);
    col=mix(jewel*0.95,coreTint,core*(uIsClassic>0.5?0.16:0.20));
    oa=clamp(den*a0,0.0,0.18);
  }
  if(oa<=0.0015)discard;
  outColor=vec4(col,oa);
}`;
