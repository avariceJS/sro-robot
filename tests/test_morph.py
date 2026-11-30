"""Synthetic personal-name agreement, including dictionary indeclinable surnames."""
import unittest

from sro_robot.core.morph import normalize_fio, person_triplet, review_person_triplet


class PersonTripletTests(unittest.TestCase):
    def test_fio_normalization_respects_gender_and_case_agreement(self):
        self.assertEqual(normalize_fio('Макетова Анна Петровна'), ('Макетова', 'Анна', 'Петровна'))
        self.assertEqual(normalize_fio('Макетова Ивана Петровича'), ('Макетов', 'Иван', 'Петрович'))

    def test_hyphenated_name_components_retain_each_initial(self):
        for source, expected in (
            (('Иванов-Петров', 'Иван', 'Петрович'), ('Иванов-Петров', 'Иван', 'Петрович')),
            (('Ивановой-Петровой', 'Анны', 'Сергеевны'), ('Иванова-Петрова', 'Анна', 'Сергеевна')),
            (('Петровой', 'Анны-Марии', 'Сергеевны'), ('Петрова', 'Анна-Мария', 'Сергеевна')),
        ):
            with self.subTest(source=source):
                self.assertEqual(person_triplet(source), expected)
                self.assertEqual(normalize_fio(' '.join(source)), expected)

    def test_known_indeclinable_surname_preserves_spelling_for_both_genders(self):
        for source, expected in (
            (('Дюма', 'Анна', 'Петровна'), ('Дюма', 'Анна', 'Петровна')),
            (('Дюма', 'Анны', 'Петровны'), ('Дюма', 'Анна', 'Петровна')),
            (('Дюма', 'Петру', 'Ивановичу'), ('Дюма', 'Пётр', 'Иванович')),
        ):
            with self.subTest(source=source):
                self.assertEqual(person_triplet(source), expected)

    def test_indeclinable_exception_keeps_unknown_and_conflicting_names_rejected(self):
        for source in (
            ('Фальштестенко', 'Анна', 'Петровна'),
            ('Дюма', 'Анна', 'Петрович'),
            ('Дюма', 'Анну', 'Петровны'),
            ('Иванов', 'Анна', 'Петровна'),
        ):
            with self.subTest(source=source):
                self.assertIsNone(person_triplet(source))

    def test_review_recovers_noun_adjective_and_compound_surnames(self):
        for source, expected in (
            ('Кочерги Алины Петровны', 'Кочерга Алина Петровна'),
            ('Кочерги Фомы Мамедовича', 'Кочерга Фома Мамедович'),
            ('Садовым Евгением Эдуардовичем', 'Садовый Евгений Эдуардович'),
            ('Воронцова-Дашкова Николая Владиславовича', 'Воронцов-Дашков Николай Владиславович'),
            ('Крандиевской-Толстой Ие Эдуардовне', 'Крандиевская-Толстая Ия Эдуардовна'),
            ('Лебедевой-Кумач Лидии Яковлевне', 'Лебедева-Кумач Лидия Яковлевна'),
        ):
            with self.subTest(source=source):
                self.assertEqual(review_person_triplet(tuple(source.split())).parts, tuple(expected.split()))

    def test_review_keeps_inconsistent_slots_and_flags_competing_readings(self):
        for source in ('Кочерги Ивана Кирпича', 'Кочерги Плана Графича', 'Новикову Романа Антиповичу'):
            with self.subTest(source=source):
                self.assertIsNone(review_person_triplet(tuple(source.split())))
        for source in ('Москвы Фомы Камаловича', 'Кочерги-Пробникову Фому Петровича',
                       'Гавальда Ивана Петровича'):
            with self.subTest(source=source):
                literal = tuple(source.split())
                result = review_person_triplet(literal)
                self.assertTrue(result.uncertain)
                self.assertEqual(result.parts[0], literal[0])
        self.assertTrue(review_person_triplet(('Луговскому', 'Родиону', 'Савватиевичу')).uncertain)
        self.assertTrue(review_person_triplet(('Рощи', 'Фомы', 'Камаловича')).uncertain)
        self.assertEqual(review_person_triplet(('Пробниковой', 'Лидие', 'Михайловне')).parts[1], 'Лидие')
