<script setup lang="ts">
import SoftwareUpdateButton from '../SoftwareUpdateButton.vue'
import { t } from '../../i18n'
</script>

<template>
  <section>
    <h2>{{ t('settings.softwareUpdate') }}</h2>
    <SoftwareUpdateButton detail />
  </section>
</template>
