<script setup lang="ts">
import { useI18n, type SupportedLocale } from '../../i18n'
import FormSelect from '../FormSelect.vue'

defineProps<{ compact?: boolean }>()
const { locale, localeDefinitions, setLocale, t } = useI18n()
</script>

<template>
  <label class="display-language-setting">
    <span>{{ t('personal.language') }}</span>
    <FormSelect :compact="compact" :model-value="locale" @change="setLocale($event as SupportedLocale)">
      <option v-for="option in localeDefinitions" :key="option.code" :value="option.code" :lang="option.code">
        {{ option.label }}
      </option>
    </FormSelect>
  </label>
</template>

<style scoped>
.display-language-setting { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px; }
.display-language-setting select { width: auto; max-width: 100%; }
</style>
