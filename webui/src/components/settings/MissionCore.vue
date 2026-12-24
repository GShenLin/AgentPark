<script setup lang="ts">
import { useId } from 'vue'
defineProps<{ active: boolean }>()
const id = useId()
const paint = (name: string) => 'url(#' + id + name + ')'
</script>

<template>
  <svg viewBox="-142 -142 284 284" class="reactor" :class="{ engaged: active }" fill="none" aria-hidden="true">
    <defs>
      <radialGradient :id="id+'field'">
        <stop stop-color="#019daa" stop-opacity=".65"/><stop offset=".63" stop-color="#006981" stop-opacity=".4"/>
        <stop offset="1" stop-color="#042436" stop-opacity="0"/>
      </radialGradient>
      <linearGradient :id="id+'alloy'" x1=".08" y1="0" x2=".84" y2=".91">
        <stop stop-color="#dcfffd"/><stop offset=".25" stop-color="#88d8e8"/><stop offset=".56" stop-color="#37849d"/>
        <stop offset=".83" stop-color="#103e60"/><stop offset="1" stop-color="#61c1d2"/>
      </linearGradient>
      <linearGradient :id="id+'glass'" x1="0" y1="0" x2=".4" y2="1">
        <stop stop-color="#25526d"/><stop offset=".5" stop-color="#061a2e"/><stop offset="1" stop-color="#031322"/>
      </linearGradient>
      <filter :id="id+'glow'" x="-60%" y="-130%" width="220%" height="360%">
        <feGaussianBlur stdDeviation="3.2" result="blur"/>
        <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>
      </filter>
    </defs>
    <circle r="140" :fill="paint('field')"/>
    <g stroke="currentColor">
      <circle r="125" opacity=".23" stroke-dasharray="2 5"/>
      <circle r="113" opacity=".42"/>
      <circle r="103" opacity=".18" stroke-width="6" stroke-dasharray="2 4.47"/>
      <circle r="90" opacity=".5" stroke-dasharray="18 6 2 6" />
      <path v-for="n in 12" :key="n" :transform="'rotate('+n*30+')'" d="M0 -107V-116 M-6 -118H6" opacity=".55"/>
      <g class="orbit">
        <circle r="112" stroke-dasharray="110 25 7 9 7 18" stroke-width="3" opacity=".88"/>
        <circle r="121" stroke-dasharray="30 160" stroke-width="1.4"/>
      </g>
      <g class="counter">
        <circle r="97" stroke-dasharray="49 24 3 4 3 18.58" stroke-width="2.5"/>
        <path d="M-5 -88L0 -82L5 -88ZM-5 88L0 82L5 88Z" fill="currentColor"/>
      </g>
    </g>
    <g v-for="n in 6" :key="n" :transform="'rotate(' + (n*60+30) + ')'">
      <path d="M-3 -132L0 -136L3 -132V-124H-3Z" fill="currentColor" opacity=".72"/>
      <path d="M-20 -80L0 -86L20 -80" stroke="currentColor" opacity=".42"/>
    </g>
    <g stroke-linejoin="round">
      <path d="M-56 -34L-38 -57L-14 -65H14L38 -57L56 -34V8L43 45L16 67H-16L-43 45L-56 8Z"
        :fill="paint('glass')" stroke="#86d6df" stroke-width="1.4"/>
      <g v-for="side in [1,-1]" :key="side" :transform="'scale('+side+' 1)'">
        <path d="M4 -62L33 -55L50 -36L47 -24L31 -26L15 -20L5 -38Z" :fill="paint('alloy')" stroke="#aceff5"/>
        <path d="M4 -62L15 -40L39 -38L31 -53Z" fill="#b0e8f4" opacity=".4"/>
        <path d="M6 -57L16 -36L39 -33" stroke="#0d4964" stroke-width="2"/>
        <path d="M44 -42L61 -57L57 -31L48 -16Z" fill="#0f465f" stroke="#99ebf6"/>
        <path d="M54 -20L65 -28L67 -6L60 18L53 21Z" :fill="paint('alloy')" stroke="#80daeb"/>
        <path d="M60 -17V2L56 12" stroke="#003546" stroke-width="3"/>
        <path d="M49 -17L42 0L19 11L9 8L16 -9L39 -19Z" fill="#010e19" stroke="#3289a5"/>
        <path d="M43 -12L34 -2L16 3L19 -4Z" fill="#8afff8" stroke="#bffffa" :filter="paint('glow')"/>
        <path d="M48 -7L53 6L39 41L25 48L31 22L15 17L38 6Z" :fill="paint('alloy')" stroke="#8ddfea"/>
        <path d="M17 17L37 19L49 2L36 12Z" fill="#ceffff"/>
        <path d="M42 19L33 37M45 10L39 17" stroke="#0a4358" stroke-width="3"/>
        <path d="M3 15L13 18L26 27L20 50L8 61L3 57Z" fill="#1c485e" stroke="#8ddfeb"/>
        <path d="M7 23L20 29L16 44L8 50M52 23L47 34" stroke="currentColor" stroke-width="2"/>
        <path d="M9 30L15 33M9 35L14 37M9 40L13 41" stroke="#020f1a" stroke-width="2.7"/>
      </g>
      <path d="M0 -64L10 -34L0 -18L-10 -34Z" fill="#0a3047" stroke="#58c5de"/>
      <path d="M0 -51L3 -35L0 -30L-3 -35Z" fill="currentColor" :filter="paint('glow')"/>
      <path d="M0 -15L8 -6L4 9H-4L-8 -6Z" :fill="paint('alloy')"/>
      <path d="M-4 20V51L0 55L4 51V20Z" fill="#051626"/>
    </g>
  </svg>
</template>

<style scoped>
.reactor { width:100%; display:block; overflow:visible }
.engaged .orbit { animation: turn 32s linear infinite }
.engaged .counter { animation: turn 18s linear infinite reverse }
@keyframes turn { to { transform: rotate(360deg) } }
@media (prefers-reduced-motion: reduce) { .engaged g { animation:none !important } }
</style>
