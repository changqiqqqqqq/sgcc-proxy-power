import { geoIdentity, geoPath } from 'd3-geo'
import type { FeatureCollection } from 'geojson'
import { useEffect, useState } from 'react'
import { getAllMonths, getPriceRange, priceColor, usePriceData } from './PriceAnalysisPanel'

function provincePaths(data: FeatureCollection) {
  const project = geoIdentity().reflectY(true).fitExtent([[12, 10], [888, 580]], data)
  const path = geoPath(project)
  return data.features.map(feature => ({
    name: String(feature.properties?.name || ''),
    d: path(feature) || '',
  }))
}

export function ProvincePriceMap() {
  const prices = usePriceData()
  const [regions, setRegions] = useState<ReturnType<typeof provincePaths>>([])
  const [failed, setFailed] = useState(false)
  const [selected, setSelected] = useState('')
  const [month, setMonth] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    fetch('/data/china-provinces.geojson', { signal: controller.signal })
      .then(response => response.json())
      .then(data => setRegions(provincePaths(data)))
      .catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [])
  const months = getAllMonths(prices ?? {}).reverse()
  const current = month || months[0]
  const { min, max } = getPriceRange(prices ?? {}, current, 'price')
  const describe = (name: string) => {
    const price = prices?.[name]?.[current]?.price
    return name + (price ? '  ' + price.toFixed(4) + ' 元/kWh' : '  暂无电价')
  }
  if (failed) return <div className="scene-module-loading">省界数据加载失败<button onClick={() => location.reload()}>重新加载</button></div>
  return <div className="province-price-map">
    <header>
      <strong>代理购电价</strong>
      {months.length > 0 && <select aria-label="电价月份" value={current} onChange={e => setMonth(e.target.value)}>
        {months.map(m => <option key={m}>{m}</option>)}
      </select>}
      <output>{selected ? describe(selected) : '选择省份查看电价'}</output>
    </header>
    <svg viewBox="0 0 900 590" aria-label="全国各省代理购电价">
      {regions.map(({ name, d }) => {
        const price = prices?.[name]?.[current]?.price
        return <path key={name} d={d} fillRule="evenodd"
          fill={price ? priceColor(price, min, max === min ? min + 0.01 : max) : '#90a4ae66'}
          tabIndex={name ? 0 : -1} aria-label={name && describe(name)}
          onFocus={() => setSelected(name)} onClick={() => setSelected(name)}
          onPointerEnter={() => setSelected(name)}>
          <title>{name && describe(name)}</title>
        </path>
      })}
    </svg>
    <footer>{regions.length ? '绿色表示较低电价，红色表示较高电价，灰色表示暂无数据' : '正在加载省界…'}</footer>
  </div>
}
