<template>
  <v-app>
    <v-main>
      <router-view />
    </v-main>
  </v-app>
 </template>

<script setup>
import { useNavBarStore } from '@/stores/navbar.store';

const store = useNavBarStore()
store.getSeasons();

</script>

<style>
#app {
  background: url('@/assets/kyykka_background.jpg') no-repeat center center fixed;
  background-size: cover;
  --v-theme-background: rgba(0, 0, 0, 0) !important;
}

.v-application {
  --v-theme-background: rgba(0, 0, 0, 0) !important;
}
</style>
