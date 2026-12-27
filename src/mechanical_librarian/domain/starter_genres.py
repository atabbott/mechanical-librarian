"""The genre list every library starts from (ADR-0118, #1347).

The text below is the reviewed list, held exactly as it was accepted. Each
line under a heading names one genre and, after the colon, the other names
that mean it. Lines under "# Two genres" give names that state two genres at
once, and lines under "# Left out" begin with "-" and give names that are
never written as a genre. `genre_list.parse_genre_list` reads it.

A change to any row is a new list: give it a new version, so its digest pin
and the derived digest move with it. Four genres have no other name; their
lines end in a space, written here as an escape so the text stays exact.
"""

from __future__ import annotations

from typing import Final

STARTER_GENRE_LIST_VERSION: Final = "starter-genre-list-v1"

STARTER_GENRE_LIST_TEXT: Final = """\
# Fiction
Adventure: Action & Adventure; Action; Adventure Stories; Adventure Fiction; Action & Adventure Fiction; Survival Stories; Sea Stories; Sea Adventures
Alternate History: Alternative History
Christian Fiction: Religious Fiction
Classics: Classic; Classic Literature; Classic Fiction; Literature Classics; Classics Fiction
Comedy: Comedy & Humor; Comedy & Humour; Humor; Humour; Humorous; Humorous Fiction; Humor & Satire; Humour & Satire; Satire; Dark Humor; Dark Humour; Parody; Stand-up Shows
Cozy Mystery: Cozy; Cosy; Cosy Mystery; Cozy Mysteries
Crime: Crime Fiction; International Mystery & Crime; Noir; Hard-Boiled; Heist
Cyberpunk:\x20
Dystopian: Dystopia; Dystopian Fiction
Epic Fantasy: Epic; High Fantasy; Epic Fantasy Fiction
Erotica: Erotic; BDSM; Erotic Literature & Fiction
Espionage: Spies & Politics; Spy Stories; Spy; Spy Fiction; Intelligence & Espionage
Fantasy: Fantasy Fiction; Low Fantasy; Dark Fantasy; Fantasy & Magic; Dragons & Mythical Creatures; Grimdark; Gaslamp; Gaslamp Fantasy; Coming of Age Fantasy; Sword & Sorcery; Progression Fantasy
Folklore & Mythology: Fairy Tales; Fairy Tales, Folk Tales & Myths; Mythology; Mythology & Folk Tales; Folklore; Folk Tales; Folk Tales & Myths; Myths & Legends; Fairy Tales, Folk Tales, Legends & Mythology
Hard Science Fiction: Hard Sci-Fi; Hard SF
Historical Fiction: Historical Novel; Historical Novels
Horror: Horror Fiction; Horror Tales; Folk Horror; Scary Stories; Ghosts; Ghost Stories; Gothic Horror
LGBTQ+: LGBTQ; LGBT; LGBTQIA+; LGBTQ+ Studies; Queer; Gay & Lesbian
LitRPG: GameLit
Literary Fiction: Literary
Magical Realism: Magic Realism
Mystery: Mysteries; Mystery Fiction; Mystery & Detective; Mystery & Suspense; Mysteries & Detectives; Detective & Mystery Stories; Detective; Traditional Detectives; Modern Detectives; Amateur Sleuths; Women Sleuths; Private Investigators; Police Procedurals; Police Procedural
Paranormal: Supernatural; Occult & Supernatural; Paranormal Fiction
Post-Apocalyptic: Apocalyptic; Apocalyptic & Post-Apocalyptic; Post-Apocalyptic Fiction
Romance: Romantic; Contemporary Romance; Clean & Wholesome; Regency; Love Stories
Science Fiction: Sci-Fi; SciFi; SF; First Contact; Alien Contact; Space Exploration; Speculative Science Fiction
Space Opera:\x20
Steampunk:\x20
Thriller: Thrillers; Suspense; Suspense Fiction; Thriller & Suspense; Thrillers & Suspense; Technothrillers; Technothriller; Psychological Thriller; Psychological Thrillers; Domestic Thrillers; Legal Thriller; Legal Thrillers; Political Thriller; Medical Thriller
Time Travel:\x20
Urban Fantasy: Paranormal & Urban
War: War & Military; Military & War; War Novels; War Stories; War Fiction; Military Fiction; Wars & Conflicts; World War II; World War I; American Civil War
Western: Westerns; Western Fiction
Women's Fiction: Contemporary Women; Chick Lit
# Form
Comics & Graphic Novels: Comics; Graphic Novels; Graphic Novel; Comic Books; Manga
Essays: Essay; Essay Collections
Plays: Drama & Plays; Theatre Plays; Dramas & Plays
Poetry: Poems
Short Stories: Anthologies & Short Stories; Anthologies; Collections & Anthologies; Short Stories (Single Author); Short Story Collections
# Readership
Children's: Children; Children's Audiobooks; Children's Books; Children's eBooks; Children's Fiction; Children's Stories; Children's Literature; Juvenile Fiction; Juvenile Nonfiction; Juvenile; Middle Grade; Chapter Books; Chapter Books & Readers; Kids; Growing Up & Facts of Life
Young Adult: YA; Teen; Teens; Teen & Young Adult; Young Adult Fiction; Young Adult Nonfiction; Children's Books - Young Adult Fiction
# Nonfiction
Arts & Entertainment: Art; Arts; Music; Film & TV; Film; Performing Arts; Entertainment & Performing Arts; Architecture; Photography; Theater; Theatre; Dance; Popular Culture; Media Studies; Art & Photography
Biography & Memoir: Biography; Biographies; Biographies & Memoirs; Biography & Autobiography; Autobiography; Memoir; Memoirs; Biography Memoir; Memoirs, Diaries & Correspondence; Diaries & Correspondence; Diaries & Journals; Autobiography & Memoir
Business: Business & Careers; Business & Economics; Career Success; Careers; Management; Management & Leadership; Leadership; Marketing; Marketing & Sales; Sales & Selling; Entrepreneurship; Business Development; Business Development & Entrepreneurship; Small Business; Small Business & Entrepreneurship; New Business Enterprises; Workplace & Organizational Behavior; Workplace & Organisational Behavior; Organizational Behavior; Workplace Culture; E-Commerce
Economics & Finance: Economics; Finance; Money & Finance; Personal Finance; Investing & Trading; Investing; Money Management & Budgeting; Corporate & Public Finance; Banks & Banking; Real Estate; Stocks
Education & Language: Education; Education & Learning; Language Learning; Words, Language & Grammar; Writing & Publishing; Study Guides & Test Preparation; Linguistics; Study Aids; Foreign Language Study
Food & Drink: Food & Wine; Food; Cooking; Cookbooks; Cookbooks, Food & Wine; Gastronomy
Health & Wellness: Health; Health & Fitness; Fitness, Diet & Nutrition; Exercise & Fitness; Diets, Nutrition & Healthy Eating; Hygiene & Healthy Living; Alternative & Complementary Medicine; Physical Illness & Disease; Medicine & Health Care Industry; Aging & Longevity; Medicine; Stress Management
History: World History; Ancient History; Social History; Civilization; Historical Nonfiction; History Nonfiction; Archaeology; Expeditions & Discoveries
Home & Garden: Crafts & Hobbies; Gardening; Gardening & Horticulture; House & Home; Pets; Pets & Animal Care; Home Design & Renovation; Interior Design & Decoration
Nature: Nature & Ecology; Outdoors & Nature; Animals & Nature; Environment; Natural History; Ecosystems & Habitats; Ecology; Conservation; Sustainable & Green Living
Philosophy: Ethics & Moral Philosophy; Ethics & Morality; Ethics
Politics & Society: Politics; Politics & Social Sciences; Politics & Government; Political Science; Social Sciences; Social Science; Sociology; Anthropology; Gender Studies; Law; Freedom & Security; Politics & Activism; Public Policy; Feminism; Current Affairs; Current Events; Future Studies; Racism & Discrimination; International Relations; Social Issues
Psychology: Psychology & Mental Health; Mental Health; Cognitive Psychology; Developmental Psychology; Social Psychology & Interactions; Psychotherapy; Emotions
Relationships & Parenting: Relationships; Parenting; Parenting & Families; Love, Dating & Attraction; Family & Relationships; Marriage & Long-Term Partnerships
Religion & Spirituality: Religion; Spirituality; Christianity; Christian Living; Buddhism; Judaism; Islam; Hinduism; Bibles; Bible Study; Bibles & Bible Study; Ministry & Evangelism; Spiritual Growth; Religious Studies; Meditation; New Thought; Other Religions, Practices & Sacred Texts
Science: Science & Engineering; Science & Technology; Science & Nature; Biological Sciences; Life Sciences; Biology; Physics; Astronomy; Astronomy & Space Science; Cosmology; Engineering; Mathematics; Earth Sciences; Evolution; Evolution & Genetics; Agricultural & Food Sciences; Neuroscience & Neuropsychology; Popular Science; Chemistry; Botany & Plants; Technology & Engineering
Self-Help: Personal Development; Self Improvement; Motivation & Self-Improvement; Personal Success; Personal Growth; Communication & Social Skills; Social & Life Skills; Time Management; Self-Esteem; Decision-Making & Problem Solving; Public Speaking; Creativity & Genius; Grief & Loss
Sports: Sports & Outdoors; Sports & Recreation; Sport; Football; Football (Soccer); Rugby; Running & Jogging; Combat Sports & Self-Defense; Cycling; Wrestling
Technology: Computers & Technology; Computers; Computer Science; Programming; Programming & Software Development; Software Development; Security & Encryption; Cybersecurity; Data Science; Machine Theory & Artificial Intelligence; Technology & Society; Content Creation & Social Media
Travel: Travel & Tourism; Travel Writing & Commentary; Adventure Travel; Travel Guides
True Crime: Con Artists, Hoaxes & Deceptions
# Two genres
Romance + Fantasy: Romantasy; Romantic Fantasy
Romance + Paranormal: Paranormal Romance
Romance + Thriller: Romantic Suspense
Romance + Comedy: Romantic Comedy; Rom-Com
Romance + Historical Fiction: Historical Romance
Romance + Erotica: Erotic Romance
Crime + Thriller: Crime Thrillers; Crime Thriller
Espionage + Thriller: Spy Thriller
Science Fiction + Thriller: Sci-Fi Thriller
Science Fiction + War: Military Science Fiction
Science Fiction + Adventure: Science Fiction Adventure
Science Fiction + Post-Apocalyptic: Post-Apocalyptic Sci-Fi
Fantasy + Historical Fiction: Historical Fantasy
History + War: Military History
History + Economics & Finance: Economic History
History + Science: History of Science
Psychology + Sports: Sports Psychology
# Left out
-Format: Audiobook; Audiobooks; Audio Book; Audio Books; Abridged; Unabridged; Hörbuch; Speech; Epub3; Ebook; eBooks; Kindle; Scifi Audiobook; Large Type Books; Audio Performances & Dramatizations; Audio Performances & Dramatisations; Dramatizations; Dramatisations
-Too broad: Fiction; General Fiction; Fiction - General; Adult Fiction; Fiction & Literature; Literature & Fiction; Literature; Genre Fiction; Novel; Novels; Novella; Nonfiction; Science Fiction & Fantasy; Sci-Fi & Fantasy; Science Fiction Fantasy; Fantasy & Science Fiction; Speculative Fiction; Mystery, Thriller & Suspense; Mystery Thriller; Thrillers & Mystery; Relationships, Parenting & Personal Development; Non-Fiction; Parenting & Personal Development
-Says nothing about the book: General; Adult; Adult Trade; Retail; Original; Web Original; Webfiction; In-Progress; Unread; No Data; Amazon; Book Club; Best; Media Tie-In; Movie, TV & Video Game Tie-Ins; TV & Video Game Tie-Ins
-Means different things: Historical; Contemporary; Modern; Military; Psychological; Political; Medical; Women; Religious; Urban; World; Animals; Culinary; Royalty; Multicultural; Art & Literature; History & Culture; Holidays; Coming of Age; Ancient; 20th Century; 21st Century; Greek & Roman; High Tech; Difficult Situations; Adventurers, Explorers & Survival; World Literature; Gothic; History & Philosophy; Occult; Serial Killers; Organized Crime; Drama
-Subject: Space; Aliens; Magic; Family; Family Life; Friendship; Murder; Betrayal; Assassins; Genetic Engineering; Space Colonies; Human-Alien Encounters; Interplanetary Voyages; Nuclear Warfare; Soldiers; Corruption; Death; Grief; Imagination; Actors; Family Secrets; Reincarnation; Vendetta; Small Town & Rural; Strong Lead; Male Lead; Non-Human Lead; Dungeon; Strategy; Vampires; Dysfunctional Families; Literary Collections; Literary Criticism; Literary History & Criticism; Authors; Politicians; Professionals & Academics; Entertainment & Celebrities
-Place or language: United States; Americas; Europe; Asia; Africa; Great Britain; North America; Middle East; Australia; Russia; Spanish; State & Local; England; British; Scotland; China; English
"""
