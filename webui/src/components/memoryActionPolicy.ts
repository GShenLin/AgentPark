import type { InjectionKey, Ref } from 'vue'

export const memoryDeleteDisabled: InjectionKey<Readonly<Ref<boolean>>> = Symbol('memoryDeleteDisabled')
