import { useTeamsStore } from "@/stores/teams.store";
import { seasonsMappings } from "@/tournament_templates";
// @ts-ignore TODO meta.env is vite/client special and should be in config file setup somehow
const baseUrl = `${import.meta.env.VITE_API_URL}/seasons`;

export const useNavBarStore = defineStore('navbar', () => {
    const selectedSeason = ref(JSON.parse(localStorage.getItem('selectedSeason')) || []);
    const currentSeason = ref(JSON.parse(localStorage.getItem('currentSeason')) || null);
    const seasons = ref([]);
    const loaded = ref(false);
    for (const key of ['allSeasons', 'allTeams', 'secondStage', 'seasonTeamAccolades']) {
        localStorage.removeItem(key);
    }

    const currentSeasonName = computed(() => {
        if (currentSeason.value !== null) {
            // "Kausi 2115" -> 2115
            return currentSeason.value["name"].split(" ")[1];
        }
        return null;
    })

    const seasonId = computed(() => {
        if (selectedSeason.value === null || selectedSeason.value.id === null) return undefined;
        return selectedSeason.value.id;
    });

    const playoffFormat = computed(() => {
        return selectedSeason.value.playoff_format;
    });

    const noBrackets = computed(() => {
        return selectedSeason.value.no_brackets;
    });

    const playoffLines = computed(() => {
        if (playoffFormat.value === undefined) return [];
        if (seasonsMappings[playoffFormat.value] == undefined) return [];
        if (selectedSeason.value.id == 27) return seasonsMappings[18].playoffLines;
        return seasonsMappings[playoffFormat.value].playoffLines
    });

    const secondStagePlayoffLines = computed(() => {
        if (playoffFormat.value === undefined) return [];
        if (seasonsMappings[playoffFormat.value] == undefined) return [];
        if (selectedSeason.value.id == 27) return seasonsMappings[18].playoffLines;
        return seasonsMappings[playoffFormat.value].second_playofflines
    });

    async function setSelectedSeasonById(id) {
        const teamStore = useTeamsStore();
        if (!seasons.value.length) {
            loaded.value = false;
            await getSeasons();

        }
        selectedSeason.value = seasons.value.find(element => element.id == id)
        localStorage.setItem('selectedSeason', JSON.stringify(selectedSeason.value))
        teamStore.getTeams();
        loaded.value = true;
    }

    function setSelectedSeason(season) {
        const teamStore = useTeamsStore();
        selectedSeason.value = season
        localStorage.setItem('selectedSeason', JSON.stringify(selectedSeason.value))
        teamStore.getTeams();
    }

    async function getSeasons() {
        const teamStore = useTeamsStore();
        const selectedSeasonId = selectedSeason.value?.id;
        loaded.value = false;
        teamStore.clearTeams();
        try {
            const response = await fetch(baseUrl, {
                method: 'GET',
                cache: 'no-store',
            });
            if (!response.ok) {
                throw new Error(`Failed to load seasons (HTTP ${response.status}).`);
            }
            const payload = await response.json();
            const allSeasons = payload[0];
            const _currentSeason = payload[1];

            currentSeason.value = _currentSeason
            localStorage.setItem('currentSeason', JSON.stringify(_currentSeason.value))

            allSeasons.sort((x, y) => { // This makes the current year top most
                if (x.name < y.name) {
                    return 1;
                } else if (x.name > y.name) {
                    return -1;
                } else {
                    return 0;
                }
            })
            selectedSeason.value = allSeasons.find(
                season => season.id === selectedSeasonId
            ) ?? currentSeason;
            localStorage.setItem('selectedSeason', JSON.stringify(selectedSeason.value))
            seasons.value = allSeasons;
            await teamStore.getTeams();

        } catch (error) {
            console.error('Failed to refresh seasons and teams.', error);
            seasons.value = [];
            teamStore.clearTeams();
        } finally {
            loaded.value = true;
        }
    }

    return {
        selectedSeason,
        seasons,
        loaded,
        seasonId,
        noBrackets,
        playoffFormat,
        playoffLines,
        secondStagePlayoffLines,
        currentSeason,
        currentSeasonName,
        setSelectedSeason,
        setSelectedSeasonById,
        getSeasons,
    }
})
