async function readRoleOptions(response, fallbackMessage) {
  const data = await response.json().catch(() => null)
  if (!response.ok) {
    throw new Error((data && data.detail) || fallbackMessage)
  }
  return data
}

export async function fetchPlayerRoleOptions(playerId) {
  const response = await fetch(`/players/${playerId}/role-options`)
  return readRoleOptions(response, 'Unable to load role projections')
}

export async function fetchTeamRoleOptions(teamId) {
  const response = await fetch(`/teams/${teamId}/role-options`)
  return readRoleOptions(response, 'Unable to load role projections')
}
