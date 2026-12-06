<template>
  <v-container class="search-page">
    <h1 class="text-h4 mb-6">Hakutulokset</h1>
    <p v-if="searchTerm" class="mb-6">
      Tulokset haulle <strong>{{ searchTerm }}</strong>
    </p>
    <p v-else class="mb-6">Kirjoita hakusana yläreunan hakukenttään.</p>

    <v-card title="Tulokset">
      <v-list v-if="combinedResults.length">
        <v-list-item
          v-for="result in combinedResults"
          :key="`${result.type}-${result.id}`"
          :title="result.name"
          :subtitle="result.subtitle"
          :to="result.to"
        />
      </v-list>
      <v-card-text v-else-if="searchTerm && !loading && !searchError">
        Hakusanalla ei löytynyt pelaajia tai joukkueita.
      </v-card-text>
    </v-card>

    <v-progress-linear v-if="loading" indeterminate color="red" class="mt-4" />
    <v-alert v-else-if="searchError" type="error" class="mt-6">
      {{ searchError }}
    </v-alert>
  </v-container>
</template>

<route lang="yaml">
meta:
  layout: "withoutSidebar"
</route>

<script setup>
import { useRoute } from 'vue-router';

const route = useRoute();
const results = ref({ players: [], teams: [] });
const loading = ref(false);
const searchError = ref('');

const searchTerm = computed(() => {
  const query = route.query.q;
  return typeof query === 'string' ? query.trim() : '';
});

const combinedResults = computed(() => {
  const query = searchTerm.value.toLocaleLowerCase('fi');
  const matches = [
    ...results.value.players.map(player => ({
      ...player,
      type: 'player',
      subtitle: 'Pelaaja',
      to: `/pelaajat/${player.id}`,
      rank: getMatchRank([player.name], query),
    })),
    ...results.value.teams.map(team => ({
      ...team,
      type: 'team',
      subtitle: team.abbreviation ? `Joukkue · ${team.abbreviation}` : 'Joukkue',
      to: `/joukkueet/${team.id}`,
      rank: getMatchRank([team.name, team.abbreviation], query),
    })),
  ];

  return matches.sort((first, second) =>
    first.rank - second.rank
    || first.name.localeCompare(second.name, 'fi')
    || first.type.localeCompare(second.type)
  );
});

function getMatchRank(values, query) {
  const ranks = values
    .filter(Boolean)
    .map(value => value.toLocaleLowerCase('fi'))
    .map(value => {
      if (value === query) return 0;
      if (value.startsWith(query)) return 1;
      if (value.split(/\s+/).some(word => word.startsWith(query))) return 2;
      if (value.includes(query)) return 3;
      return 4;
    });

  return Math.min(...ranks);
}

watch(searchTerm, async (query, _previousQuery, onCleanup) => {
  results.value = { players: [], teams: [] };
  searchError.value = '';
  loading.value = false;
  if (!query) return;

  const controller = new AbortController();
  onCleanup(() => controller.abort());
  loading.value = true;

  try {
    const url = new URL(`${import.meta.env.VITE_API_URL}/haku/`);
    url.searchParams.set('q', query);
    const response = await fetch(url, {
      signal: controller.signal,
      cache: 'no-store',
    });
    if (!response.ok) {
      throw new Error(`Hakua ei voitu tehdä (HTTP ${response.status}).`);
    }

    const payload = await response.json();
    if (!Array.isArray(payload.players) || !Array.isArray(payload.teams)) {
      throw new Error('Hakupalvelin palautti virheellisen vastauksen.');
    }
    results.value = payload;
  } catch (error) {
    if (!(error instanceof Error && error.name === 'AbortError')) {
      searchError.value = error instanceof Error
        ? error.message
        : 'Hakua ei voitu tehdä.';
    }
  } finally {
    if (!controller.signal.aborted) {
      loading.value = false;
    }
  }
}, { immediate: true });
</script>

<style scoped>
.search-page {
  max-width: 1200px;
  width: 100%;
}
</style>
