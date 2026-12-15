import test from 'node:test'
import assert from 'node:assert/strict'
import { canEdit, pending, charCount, validText, postLink, botLink, reactionStatus } from '../src/newsModel.ts'

test('draft and failed posts can be edited; uncertain requires a manual check', () => {
  assert.ok(canEdit('draft') && canEdit('failed'))
  for (const state of ['published','queued','sending','uncertain']) assert.equal(canEdit(state),false)
  assert.ok(pending('queued') && pending('sending'))
  assert.equal(pending('uncertain'),false)
})
test('trimmed Unicode limits match API code point counts', () => {
  assert.equal(charCount('😂А'),2)
  assert.equal(validText('   ',3600),false)
  assert.equal(validText('  '+ '🟣'.repeat(120),120),true)
  assert.equal(validText('🟣'.repeat(121),120),false)
})
test('links can only target a public or private Telegram post', () => {
  assert.equal(postLink('https://t.me/News_bot/1'),'https://t.me/News_bot/1')
  assert.equal(postLink('https://t.me/c/12345/1'),'https://t.me/c/12345/1')
  for (const url of ['https://t.me.fake.test/Test/10','javascript:alert(0)','https://t.me/foo?redirect=1',null]) {
    assert.equal(postLink(url),null)
  }
})

test('links to the bot are direct and require a valid configured username', () => {
  assert.equal(botLink('Wood_Family_bot'),'https://t.me/Wood_Family_bot')
  for (const username of [null,'','other?start=bogus','@invalid','a/bot','a'.repeat(33)]) {
    assert.equal(botLink(username),null)
  }
})

test('an unknown reaction setting is distinct from disabled reactions', () => {
  assert.equal(reactionStatus(true),'Разрешены')
  assert.equal(reactionStatus(false),'Выключены')
  assert.equal(reactionStatus(null),'Статус неизвестен')
})
