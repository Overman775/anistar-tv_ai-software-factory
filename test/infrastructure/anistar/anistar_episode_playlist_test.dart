import 'package:anistar/parsing.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  final parser = AnistarHtmlParser(Uri.parse('https://example.test/'));

  String entry(String id, String title, {String extra = ''}) =>
      "{media_id:'$id',title:'$title',image:'/preview-$id.jpg',viewing:true,"
      "files:[{title:'720',file:'https://cdn.test/$id.m3u8'}]$extra}";

  test('519 distinct entries retain decimal labels and their own data after reorder', () {
    final records = <String>[
      for (var i = 674; i <= 1180; i++) entry('$i', 'Серия $i'),
      for (var i = 0; i < 12; i++) entry('decimal$i', i == 0 ? '1120,5' : '${700 + i}.5'),
    ];
    final first = parser.episodes('var playlst=[${records.join(',')}];', animeId: 3274);
    final reversed = parser.episodes('var playlst=[${records.reversed.join(',')}];', animeId: 3274);
    expect(first, hasLength(519));
    expect(first.map((item) => item.key).toSet(), hasLength(519));
    final decimal = first.singleWhere((item) => item.title == '1120,5');
    final again = reversed.singleWhere((item) => item.key == decimal.key);
    expect(decimal.numberText, '1120,5');
    expect(decimal.number, 0);
    expect(again.previewUri, decimal.previewUri);
    expect(again.sources.single.manifestUri, decimal.sources.single.manifestUri);
    expect(again.isWatched, isTrue);
    expect(again.sourceIndex, isNot(decimal.sourceIndex));
  });

  test('named episode and literal empty list differ from malformed input', () {
    final special = parser.episodes("var playlst=[${entry('special', 'Эпизод о Сабо')}];", animeId: 1).single;
    expect(special.numberText, isNull);
    expect(special.key, isNotNull);
    expect(special.isAvailable, isTrue);
    expect(parser.episodes('var playlst=[];', animeId: 1), isEmpty);
    expect(() => parser.episodes("var playlst=[{title:'Серия 1'}];", animeId: 1), throwsA(isA<AnistarFailure>()));
    expect(() => parser.episodes('var playlst=[{', animeId: 1), throwsA(isA<AnistarFailure>()));
    final mixed = parser.episodes(
      "var playlst=[{title:'bad'},${entry('ok', 'Серия 2')},{title:'Серия 3',files:[]}];",
      animeId: 1,
    );
    expect(mixed.map((item) => item.title), ['Серия 2', 'Серия 3']);
    expect(mixed.last.isAvailable, isFalse);
  });

  test('copies collapse; conflicting identities cannot launch or mark', () {
    final copy = entry('same', 'Серия 1');
    final records = [
      copy,
      copy,
      entry('conflict', 'Серия 2'),
      entry('conflict', 'Серия 3'),
      "{title:' Special ',files:[]}",
      "{title:'special',files:[]}",
      entry('other', 'Серия 1'),
    ];
    final episodes = parser.episodes('var playlst=[${records.join(',')}];', animeId: 1);
    expect(episodes, hasLength(6));
    expect(episodes.first.key, isNotNull);
    expect(episodes.where((item) => item.title == 'Серия 1').map((item) => item.key).toSet(), hasLength(2));
    for (final item in episodes.skip(1).take(4)) {
      expect(item.key, isNull);
      expect(item.isAvailable, isFalse);
      expect(item.isWatched, isFalse);
      expect(item.sources, isEmpty);
    }
  });

  test('interleaved groups preserve first source position and compare complete records', () {
    const source = """
var playlst=[
      {media_id:'a',title:'Серия 1',files:[],meta:{x:1,y:[2,3]}},
      {media_id:'b',title:'Серия 2',files:[]},
      {meta:{y:[2,3],x:1},files:[],title:'Серия 1',media_id:'a'},
      {media_id:'b',title:'Серия 2',files:[],viewing:true},
      {media_id:'c',title:'Серия 3',files:[]}];""";
    final episodes = parser.episodes(source, animeId: 1);
    expect(episodes.map((episode) => episode.sourceIndex), [0, 1, 3, 4]);
    expect(episodes[0].key, isNotNull);
    expect(episodes[1].key, isNull);
    expect(episodes[2].key, isNull);
    expect(episodes[3].key, isNotNull);
  });
}
