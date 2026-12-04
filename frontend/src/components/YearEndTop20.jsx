import { useEffect, useRef, useState } from 'react'
import './YearEndTop20.css'
import SeasonRecap from './SeasonRecap.jsx'
import PlayerAvatar from './PlayerAvatar'

function YearEndTop20() {
  const [seasons, setSeasons] = useState([])
  const [selectedYear, setSelectedYear] = useState('')
  const [selectedPlayer, setSelectedPlayer] = useState(null)
  const [recapSeason, setRecapSeason] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const posterRef = useRef(null)

  useEffect(() => {
    let cancelled = false

    async function loadRankings() {
      try {
        const response = await fetch('/tournaments/yearly-top-20')
        if (!response.ok) throw new Error(`HTTP ${response.status}`)
        const data = await response.json()
        if (!cancelled) setSeasons(data)
      } catch (err) {
        if (!cancelled) setError(err.message || 'Unable to load year-end rankings.')
      } finally {
        if (!cancelled) setLoading(false)
      }
    }

    loadRankings()
    return () => {
      cancelled = true
    }
  }, [])

  const activeYear = selectedYear || String(seasons[0]?.year || '')
  const activeSeason = seasons.find((season) => String(season.year) === activeYear)

  useEffect(() => {
    if (!selectedPlayer) return undefined

    const closeOnEscape = (event) => {
      if (event.key === 'Escape') setSelectedPlayer(null)
    }
    window.addEventListener('keydown', closeOnEscape)
    return () => window.removeEventListener('keydown', closeOnEscape)
  }, [selectedPlayer])

  const downloadPlayerGraphic = async () => {
    const poster = posterRef.current
    if (!poster) return

    try {
      await document.fonts?.ready
      const bounds = poster.getBoundingClientRect()
      const scale = 2
      const canvas = document.createElement('canvas')
      canvas.width = Math.round(bounds.width * scale)
      canvas.height = Math.round(bounds.height * scale)
      const context = canvas.getContext('2d')
      if (!context) throw new Error('Canvas is unavailable')
      context.scale(scale, scale)
      const styles = getComputedStyle(poster)
      const background = context.createLinearGradient(0, 0, bounds.width, bounds.height)
      background.addColorStop(0, '#2b2530')
      background.addColorStop(0.55, '#182235')
      background.addColorStop(1, '#0b111e')
      context.fillStyle = background
      context.fillRect(0, 0, bounds.width, bounds.height)

      const roundRect = (x, y, width, height, radius, color) => {
        context.fillStyle = color
        context.beginPath()
        context.roundRect(x, y, width, height, radius)
        context.fill()
      }
      const text = (value, x, y, font, color, maxWidth) => {
        context.font = font
        context.fillStyle = color
        context.fillText(value, x, y, maxWidth)
      }

      context.strokeStyle = 'rgba(255,255,255,.15)'
      context.lineWidth = 1
      context.strokeRect(0.5, 0.5, bounds.width - 1, bounds.height - 1)
      roundRect(24, 24, 5, bounds.height - 48, 3, '#f97316')
      text('YEAR-END TOP 20', 48, 53, '800 14px system-ui, sans-serif', '#fbbf24')
      text(`${activeYear} SEASON`, 48, 78, '700 12px system-ui, sans-serif', '#a7b0c2')

      const portrait = poster.querySelector('img')
      if (portrait?.complete && portrait.naturalWidth) {
        const x = bounds.width - 172
        const y = 48
        context.save()
        context.beginPath()
        context.arc(x + 58, y + 58, 58, 0, Math.PI * 2)
        context.clip()
        context.drawImage(portrait, x, y, 116, 116)
        context.restore()
        context.strokeStyle = 'rgba(251,191,36,.8)'
        context.lineWidth = 2
        context.beginPath()
        context.arc(x + 58, y + 58, 59, 0, Math.PI * 2)
        context.stroke()
      }

      text(`#${selectedPlayer.rank}`, 48, 165, '900 60px system-ui, sans-serif', '#fbbf24')
      text(selectedPlayer.player_name, 48, 212, '900 34px system-ui, sans-serif', '#f8fafc', bounds.width - 240)
      text(`${selectedPlayer.team_name || 'Free agent'}${selectedPlayer.role ? `  ·  ${selectedPlayer.role}` : ''}`, 50, 238, '600 15px system-ui, sans-serif', '#a7b0c2', bounds.width - 100)

      const stats = [
        ['RATING', Number(selectedPlayer.rating).toFixed(2)],
        ['MAPS PLAYED', String(selectedPlayer.maps_played)],
        ['K / D / A', `${selectedPlayer.kills} / ${selectedPlayer.deaths} / ${selectedPlayer.assists}`],
        ['K/D RATIO', Number(selectedPlayer.kd_ratio).toFixed(2)],
        ['AVG ADR', Number(selectedPlayer.adr).toFixed(1)],
        ['K/D DIFF', `${selectedPlayer.kd_diff > 0 ? '+' : ''}${selectedPlayer.kd_diff}`],
      ]
      const columns = 3
      const gap = 12
      const cardWidth = (bounds.width - 96 - gap * (columns - 1)) / columns
      const cardHeight = 68
      const statTop = 272
      stats.forEach(([label, value], index) => {
        const x = 48 + (index % columns) * (cardWidth + gap)
        const y = statTop + Math.floor(index / columns) * (cardHeight + 12)
        roundRect(x, y, cardWidth, cardHeight, 10, index === 0 ? 'rgba(249,115,22,.13)' : 'rgba(255,255,255,.055)')
        context.strokeStyle = index === 0 ? 'rgba(249,115,22,.5)' : 'rgba(148,163,184,.18)'
        context.stroke()
        text(label, x + 13, y + 24, '800 10px system-ui, sans-serif', '#9ba7bd', cardWidth - 22)
        text(value, x + 13, y + 50, '800 18px system-ui, sans-serif', index === 0 ? '#fbbf24' : '#f8fafc', cardWidth - 22)
      })

      const honorY = statTop + 2 * (cardHeight + 12) + 26
      text(`SEASON HONORS  ·  MVP ${selectedPlayer.mvp_count}  ·  EVP ${selectedPlayer.evp_count}`, 48, honorY, '800 13px system-ui, sans-serif', '#dbe2ee', bounds.width - 96)
      const honorLines = selectedPlayer.honors?.slice(0, 2) || []
      honorLines.forEach((honor, index) => {
        const y = honorY + 17 + index * 32
        roundRect(48, y, bounds.width - 96, 27, 7, 'rgba(255,255,255,.04)')
        text(honor.event_name, 60, y + 18, '700 11px system-ui, sans-serif', '#f1f5f9', bounds.width - 190)
        text(honor.award, bounds.width - 94, y + 18, '900 10px system-ui, sans-serif', honor.award === 'MVP' ? '#fde047' : '#93c5fd', 50)
      })
      text('CS MANAGER  ·  SEASON LEADERBOARD', 48, bounds.height - 25, '700 10px system-ui, sans-serif', '#78859c')

      const link = document.createElement('a')
      link.download = `top-20-${activeYear}-${String(selectedPlayer.player_name).toLowerCase().replace(/[^a-z0-9]+/g, '-')}.png`
      link.href = canvas.toDataURL('image/png')
      link.click()
    } catch (downloadError) {
      setError(`Could not create player graphic: ${downloadError.message}`)
    }
  }

  return (
    <section className="year-end-rankings">
      {recapSeason && <SeasonRecap season={recapSeason} onClose={() => setRecapSeason(null)} />}
      <header className="year-end-header">
        <div>
          <p className="year-end-eyebrow">Season honors</p>
          <h1>Year-End Top 20</h1>
          <p>Annual tournament performance, with MVP and EVP honors tracked by season.</p>
        </div>
        {seasons.length > 0 && (
          <label className="year-select">
            <span>Season</span>
            <select
              aria-label="Select year-end ranking season"
              value={activeYear}
              onChange={(event) => setSelectedYear(event.target.value)}
            >
              {seasons.map((season) => (
                <option key={season.year} value={season.year}>{season.year}</option>
              ))}
            </select>
          </label>
        )}
      </header>

      {activeSeason?.players?.length > 0 && <button type="button" className="btn-secondary" style={{ marginBottom: '1rem' }} onClick={() => setRecapSeason(activeSeason)}>Play season countdown ↗</button>}
      {loading && <p className="year-end-message">Loading year-end rankings…</p>}
      {error && <p className="year-end-message year-end-error">Could not load rankings: {error}</p>}
      {!loading && !error && !activeSeason && (
        <div className="year-end-empty">
          <h2>No season rankings yet</h2>
          <p>The Top 20 is archived when you advance from December into the next year.</p>
        </div>
      )}
      {activeSeason && (
        <div className="year-end-table-wrap">
          <table className="year-end-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Player</th>
                <th>Team</th>
                <th>Rating</th>
                <th>Maps</th>
                <th>K / D / A</th>
                <th>ADR</th>
                <th>MVP</th>
                <th>EVP</th>
              </tr>
            </thead>
            <tbody>
              {activeSeason.players.map((player) => (
                <tr
                  key={player.player_id}
                  className="year-end-player-row"
                  onClick={() => setSelectedPlayer(player)}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' || event.key === ' ') {
                      event.preventDefault()
                      setSelectedPlayer(player)
                    }
                  }}
                  tabIndex={0}
                  aria-label={`View ${player.player_name}'s ${activeYear} season details`}
                >
                  <td className="year-end-rank">{player.rank}</td>
                  <td>
                    <button
                      className="year-end-player-trigger"
                      type="button"
                      onClick={(event) => {
                        event.stopPropagation()
                        setSelectedPlayer(player)
                      }}
                    >
                      <PlayerAvatar player={player} />{player.player_name}
                    </button>
                    {player.role && <span className="year-end-role">{player.role}</span>}
                  </td>
                  <td>{player.team_name}</td>
                  <td className="year-end-rating">{Number(player.rating).toFixed(2)}</td>
                  <td>{player.maps_played}</td>
                  <td>{player.kills} / {player.deaths} / {player.assists}</td>
                  <td>{Number(player.adr).toFixed(1)}</td>
                  <td>{player.mvp_count}</td>
                  <td>{player.evp_count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {selectedPlayer && (
        <div
          className="year-player-modal-backdrop"
          onClick={(event) => {
            if (event.target === event.currentTarget) setSelectedPlayer(null)
          }}
        >
          <section
            className="year-player-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="year-player-modal-title"
          >
            <button
              className="year-player-modal-close"
              type="button"
              aria-label="Close player details"
              onClick={() => setSelectedPlayer(null)}
            >
              ×
            </button>
            <header className="year-player-modal-header">
              <span className="year-player-modal-rank">#{selectedPlayer.rank} · {activeYear}</span>
              <h2 id="year-player-modal-title"><PlayerAvatar player={selectedPlayer} size={64} eager />{selectedPlayer.player_name}</h2>
              <p>
                {selectedPlayer.team_name}
                {selectedPlayer.role ? ` · ${selectedPlayer.role}` : ''}
              </p>
            </header>

            <div className="year-player-poster-tools">
              <button type="button" className="btn-secondary" onClick={downloadPlayerGraphic}>Download player graphic</button>
            </div>

            <div className="year-player-poster-source" ref={posterRef} aria-hidden="true">
              <div className="year-player-poster-kicker">{activeYear} · YEAR-END TOP 20</div>
              <div className="year-player-poster-name">#{selectedPlayer.rank} {selectedPlayer.player_name}</div>
              <div className="year-player-poster-team">{selectedPlayer.team_name}{selectedPlayer.role ? ` · ${selectedPlayer.role}` : ''}</div>
              <div className="year-player-poster-stats">Rating {Number(selectedPlayer.rating).toFixed(2)} · {selectedPlayer.maps_played} maps · {selectedPlayer.kills}/{selectedPlayer.deaths}/{selectedPlayer.assists}</div>
              <div className="year-player-poster-avatar"><PlayerAvatar player={selectedPlayer} size={1} eager /></div>
            </div>

            <div className="year-player-stat-grid">
              <div className="year-player-stat-card year-player-stat-highlight">
                <span>Rating</span>
                <strong>{Number(selectedPlayer.rating).toFixed(2)}</strong>
              </div>
              <div className="year-player-stat-card">
                <span>Maps played</span>
                <strong>{selectedPlayer.maps_played}</strong>
              </div>
              <div className="year-player-stat-card">
                <span>K / D / A</span>
                <strong>{selectedPlayer.kills} / {selectedPlayer.deaths} / {selectedPlayer.assists}</strong>
              </div>
              <div className="year-player-stat-card">
                <span>K/D ratio</span>
                <strong>{Number(selectedPlayer.kd_ratio).toFixed(2)}</strong>
              </div>
              <div className="year-player-stat-card">
                <span>K/D difference</span>
                <strong>{selectedPlayer.kd_diff > 0 ? '+' : ''}{selectedPlayer.kd_diff}</strong>
              </div>
              <div className="year-player-stat-card">
                <span>Average ADR</span>
                <strong>{Number(selectedPlayer.adr).toFixed(1)}</strong>
              </div>
            </div>

            <section className="year-player-honors">
              <div className="year-player-honors-heading">
                <div>
                  <p className="year-end-eyebrow">Season honors</p>
                  <h3>Event awards</h3>
                </div>
                <div className="year-player-honor-counts">
                  <span className="year-player-award-badge mvp">MVP · {selectedPlayer.mvp_count}</span>
                  <span className="year-player-award-badge evp">EVP · {selectedPlayer.evp_count}</span>
                </div>
              </div>
              {selectedPlayer.honors?.length ? (
                <ul className="year-player-honor-list">
                  {selectedPlayer.honors.map((honor) => (
                    <li key={`${honor.month}-${honor.event_name}-${honor.award}`}>
                      <div>
                        <strong>{honor.event_name}</strong>
                        <span>
                          {new Date(Number(activeYear), honor.month - 1).toLocaleString(undefined, { month: 'long' })}
                          {honor.placement ? ` · ${honor.placement}` : ''}
                          {` · ${Number(honor.event_rating).toFixed(2)} rating`}
                        </span>
                      </div>
                      <span className={`year-player-award-badge ${honor.award === 'MVP' ? 'mvp' : 'evp'}`}>
                        {honor.award}
                      </span>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="year-player-no-honors">No MVP or EVP awards this season.</p>
              )}
            </section>
          </section>
        </div>
      )}
    </section>
  )
}

export default YearEndTop20
