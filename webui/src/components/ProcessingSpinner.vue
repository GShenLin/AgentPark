<template>
  <span class="session-spinner" aria-hidden="true" />
</template>

<style scoped>
/* Rotation communicates ongoing work, including when decorative motion is reduced. */
.session-spinner { display: block; flex: none; box-sizing: border-box; width: 11px; height: 11px; border: 1px solid currentColor; border-left-color: transparent; border-radius: 50%; animation: session-spin 0.85s linear infinite; }
@keyframes session-spin { to { transform: rotate(360deg); } }
</style>
