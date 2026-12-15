import test from 'node:test'
import assert from 'node:assert/strict'
import { formatPrice, matchesTariff, parseDuration, parsePrice, priceInput, textLength, validDescription, validTitle } from '../src/tariffModel.ts'

test('blank price means quote, numeric inputs are converted to exact minor units', () => {
  for (const [text, expected] of [['',null],['   ',null],['0,01',1],['0.29',29],[' 12,5 ',1250],
    ['12.50',1250],['99999999,99',9999999999],['2100',210000]]) {
    assert.equal(parsePrice(text),expected)
    assert.equal(parsePrice(priceInput(expected)),expected)
  }
})

test('malformed, zero and excessive prices are invalid, never a quote', () => {
  for (const text of ['0','00,00','-0.01','+4','10.','12,345','12e3','1 000,00','3.14.15',
    '0x10','Infinity','NaN','99999999999999999','100000000.00']) {
    assert.equal(parsePrice(text),undefined,text)
  }
})

test('price label preserves currency and precision, including a known one-cent price', () => {
  assert.equal(formatPrice({price_minor:null,currency:'RUB'}),'Цена по запросу')
  for (const [currency, symbol] of [['RUB','₽'],['USD','$'],['EUR','€']]) {
    const label=formatPrice({price_minor:1,currency})
    assert.ok(label.includes('0,01') && label.includes(symbol), label)
  }
})

test('duration in months is an integer from one to 120', () => {
  assert.equal(parseDuration('1'),1)
  assert.equal(parseDuration(' 120 '),120)
  for (const text of ['0','121','-3','1.5','2e1','+12','']) assert.equal(parseDuration(text),undefined)
})

test('catalog text uses trimmed Unicode lengths and a single-line title', () => {
  assert.ok(validTitle('🟢'.repeat(48)))
  for (const title of ['  ','x'.repeat(49),'line\nline','line\rline','line\u2028line','a\tb']) assert.equal(validTitle(title),false)
  assert.equal(textLength('  '+ '🟠'.repeat(360)+'\n'),360)
  assert.ok(validDescription('') && validDescription('🟠'.repeat(360)) && validDescription('a\nb\tc'))
  assert.equal(validDescription('a\0b'), false)
  assert.equal(validDescription('🟠'.repeat(361)), false)
})

test('service and archive filters intersect without changing the catalog', () => {
  const tariffs = [
    {service:'vpn',active:true},{service:'claude',active:false},{service:'vpn',active:false},
  ]
  const visible=(service,status)=>tariffs.filter(t=>matchesTariff(t,service,status))
  assert.equal(visible('','all').length,3)
  assert.equal(visible('vpn','all').length,2)
  assert.equal(visible('','archived').length,2)
  assert.deepEqual(visible('vpn','active'),[tariffs[0]])
  assert.deepEqual(visible('claude','archived'),[tariffs[1]])
  assert.deepEqual(visible('chatgpt','active'),[])
})
